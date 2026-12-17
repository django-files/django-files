import logging
import math
import os
from io import BytesIO

from django.conf import settings
from django.core.files import File
from home.models import Files
from home.util.geolocation import city_state_from_exif
from PIL import ExifTags, Image, ImageOps, TiffImagePlugin

log = logging.getLogger("app")


def image_exceeds_pixel_budget(path: str) -> bool:
    """
    True when the image has more pixels than the container can afford to
    decode (settings.UPLOAD_MAX_IMAGE_PIXELS, derived from the cgroup memory
    limit). Image.open only parses the header here, so the check itself
    costs no decode memory. Pillow's own decompression-bomb error (raised at
    open for images over 2x MAX_IMAGE_PIXELS) also counts as over budget.
    """
    max_pixels = settings.UPLOAD_MAX_IMAGE_PIXELS
    if not max_pixels:
        return False
    try:
        with Image.open(path) as image:
            width, height = image.size
    except Image.DecompressionBombError:
        log.warning("image_exceeds_pixel_budget: %s exceeds the Pillow hard pixel limit", path)
        return True
    if width * height > max_pixels:
        log.warning(
            "image_exceeds_pixel_budget: %s is %dx%d (%d px), over the %d px budget",
            path,
            width,
            height,
            width * height,
            max_pixels,
        )
        return True
    return False


class ImageProcessor(object):
    def __init__(
        self, local_path: str, default_remove_exif: bool, default_exif_geo: bool, ctx, detected_extension: str = None
    ):
        self.local_path = local_path
        if ctx.get("strip_exif") is not None:
            self.remove_exif = ctx.get("strip_exif")
        else:
            self.remove_exif = default_remove_exif
        if ctx.get("strip_gps") is not None:
            self.remove_exif_geo = ctx.get("strip_gps")
        else:
            self.remove_exif_geo = default_exif_geo
        self.exif = {}
        self.meta = {}
        self.tmp_thumb = os.path.splitext(self.local_path)[0] + "_thumb" + os.path.splitext(self.local_path)[1]
        self.detected_extension = detected_extension

    def process_file(self) -> None:
        # TODO: Concatenate Logic to This Function
        # processes image files, collects or strips exif, sets metadata
        with Image.open(self.local_path) as image:
            self.meta["PILImageWidth"], self.meta["PILImageHeight"] = image.size
            if self.remove_exif:
                return self.strip_exif(image, self.local_path)
            log.info("Parsing and storing EXIF: %s", self.local_path)
            image, exif_clean, exif = self._handle_exif(image)
            if self.remove_exif_geo:
                # GPS was stripped from exif; resave to apply the change and preserve everything else
                image_kwargs = {"format": self.detected_extension, "exif": exif}
                if image.format == "JPEG":
                    image_kwargs["quality"] = "keep"
                if xmp := image.info.get("xmp"):
                    image_kwargs["xmp"] = xmp
                image.save(self.local_path, **image_kwargs)
            # determine photo area from gps and store in metadata
            if area := city_state_from_exif(exif_clean.get("GPSInfo")):
                self.meta["GPSArea"] = area
            self.exif = self.cast(exif_clean)

    def _handle_exif(self, image: Image) -> tuple:
        # TODO: Remove Basic Logic from here and put it all in one function
        # takes an image, returns image, dictionary of exif data, and modified exif data
        # does not collect gps data if strip_gps true
        exif_clean = {}
        exif = image.getexif()
        if self.remove_exif_geo:
            image, exif = self.strip_gps_raw_exif(image, exif)
        try:
            # get_exif tends to not have all data we need, so we call _get_exif, if that fails
            # we fail back to get_exif for all exif attrs
            _getexif = image._getexif() if hasattr(image, "_getexif") else {}
            exif_data = {ExifTags.TAGS[k]: v for k, v in _getexif.items() if k in ExifTags.TAGS}
            for k, v in exif_data.items():
                exif_clean[k] = v.decode() if isinstance(v, bytes) else str(v)
        except Exception as error:
            log.info("Error processing exif, using fallback: %s", error)
            for tag, value in exif.items():
                exif_clean[ExifTags.TAGS.get(tag, tag)] = value
        exif_clean["GPSInfo"] = exif.get_ifd(ExifTags.IFD.GPSInfo)
        try:
            exif_clean["xmpmeta"] = image.getxmp()["xmpmeta"]
        except Exception as error:
            log.debug(f"Failed to read xmp metadata: {error}")
        return image, exif_clean, exif

    @classmethod
    def cast(cls, v):
        # casts exif nested json into nested dictionary
        if isinstance(v, TiffImagePlugin.IFDRational):
            try:
                v = float(v)
            except ZeroDivisionError as error:
                log.debug("error: %s", error)
                return 0
        if isinstance(v, float):
            # NaN/Infinity serialize to invalid JSON, which the exif JSONField's
            # CHECK constraint rejects (a 500 on upload). Pillow 13+ returns NaN
            # from float(IFDRational) for a zero denominator, e.g. a 0/0 GPS
            # rational, where older versions raised the ZeroDivisionError above.
            return v if math.isfinite(v) else 0
        elif isinstance(v, tuple):
            return tuple(cls.cast(t) for t in v)
        elif isinstance(v, bytes):
            return v.decode(errors="replace").replace("\u0000", "")
        elif isinstance(v, dict):
            for kk, vv in v.items():
                v[kk] = cls.cast(vv)
            return v
        elif isinstance(v, str):
            # this is needed because with postgres the null unicode characters are not filtered when writing the object
            return v.replace("\u0000", "")
        else:
            return v

    @staticmethod
    def strip_gps_raw_exif(image: Image, exif: dict) -> tuple:
        # accepts raw exif object from PIL, returns object with no GPS data
        log.info("Stripping EXIF GPS")
        if 0x8825 in exif:
            del exif[0x8825]
        return image, exif

    @staticmethod
    def strip_exif(image: Image, local_path: str) -> None:
        # accepts image and file, rewrites image file without exif
        log.info("Stripping EXIF: %s", local_path)
        # tobytes/frombytes moves raw pixel data (W*H*channels bytes);
        # putdata(getdata()) built a Python tuple per pixel, which costs
        # gigabytes on large photos and OOM-killed the worker
        with Image.frombytes(image.mode, image.size, image.tobytes()) as new:
            if "P" in image.mode:
                new.putpalette(image.getpalette())
            new.save(local_path)


def thumbnail_processor(file: Files, local_path: str = None, extension: str = None):
    # generate thumbnail from a local file when one is available (upload path)
    # to avoid a wasteful redownload; fall back to reading from storage
    source = local_path if local_path else BytesIO(file.file.read())
    with Image.open(source) as image:
        # capture the format before transforms — exif_transpose and convert
        # return new Image objects that don't carry the original format
        fmt = extension or image.format
        image = ImageOps.exif_transpose(image)
        # TODO: check resolution is not already small, if it is don't bother generating a thumbnail
        image.thumbnail((512, 512))
        # Palette-mode images (GIF, some PNGs) cannot be saved as JPEG.
        # Convert P→RGBA (preserving transparency) or P→RGB before the JPEG
        # format check below flattens any remaining alpha channel.
        if image.mode == "P":
            image = image.convert("RGBA" if image.info.get("transparency") is not None else "RGB")
        # JPEG has no alpha channel — flatten RGBA/LA onto a white background.
        if image.mode in ("RGBA", "LA"):
            background = Image.new("RGB", image.size, (255, 255, 255))
            background.paste(image, mask=image.split()[-1])
            image = background
        # render in memory (thumbnails are ≤512px) — a predictable /tmp path
        # derived from a user-influenced filename is a symlink/clobber hazard
        thumb = BytesIO()
        image.save(thumb, format=fmt)
    thumb.seek(0)
    # we cannot call update, we must explicitly save, here since the hooks that upload the file will not happen
    file.thumb = File(thumb, name=file.name)
    file.save()
