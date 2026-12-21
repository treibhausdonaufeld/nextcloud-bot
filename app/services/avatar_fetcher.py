import base64
import hashlib
import logging
import os
import tempfile
from functools import cached_property
from io import BytesIO
from pathlib import Path
from typing import List, NamedTuple, Optional

import requests
from PIL import Image, ImageOps

from app.models.user import NCUser, NCUserList
from app.services.config import AvatarConfig
from app.settings import settings

logger = logging.getLogger()


def to_jpeg(content: bytes, quality: int = 90) -> bytes:
    """Decode an image completely and re-encode it as a baseline JPEG.

    `Image.load()` decodes every pixel, so a truncated or corrupt file raises
    here instead of ending up as a half-drawn picture. Camera photos are
    turned upright according to their EXIF orientation, and transparent
    areas (Nextcloud and authentik often hand out PNGs) are laid onto white
    rather than turning black when the alpha channel is dropped.
    """
    with Image.open(BytesIO(content)) as image:
        image.load()
        image = ImageOps.exif_transpose(image)
        if image.mode in ("RGBA", "LA") or (
            image.mode == "P" and "transparency" in image.info
        ):
            rgba = image.convert("RGBA")
            flat = Image.new("RGB", rgba.size, "white")
            flat.paste(rgba, mask=rgba.getchannel("A"))
            image = flat
        else:
            image = image.convert("RGB")
        out = BytesIO()
        image.save(out, "JPEG", quality=quality)
        return out.getvalue()


def write_atomically(path: Path, content: bytes) -> None:
    """Write `content` to `path` so readers never see a partial file."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def to_thumbnail(content: bytes, size: int = 48) -> bytes:
    """A small square JPEG of the photo, cropped to its centre.

    Used for the inline avatars in the member list, where a full photo per
    row would make the page heavy.
    """
    with Image.open(BytesIO(to_jpeg(content))) as image:
        thumb = ImageOps.fit(image, (size, size), Image.LANCZOS)
        out = BytesIO()
        thumb.save(out, "JPEG", quality=80)
        return out.getvalue()


class AvatarResult(NamedTuple):
    content: bytes
    # Additional base names (without extension) the avatar should also be saved as
    extra_names: List[str]
    # True for an image the source generated because the user uploaded none
    # (Nextcloud's initials avatar, authentik's default picture). It is still
    # stored for other consumers of the avatar folder, but never shown as the
    # user's profile photo.
    is_placeholder: bool = False


# authentik's own stand-in picture for users without an avatar
AUTHENTIK_DEFAULT_AVATAR_MARKER = "user_default"


class AvatarFetcher:
    NEXTCLOUD_AVATAR_URL = "/index.php/avatar/{username}/200?v=1"
    REQUEST_TIMEOUT = 10
    AUTHENTIK_USERS_URL = "/api/v3/core/users/"

    config: AvatarConfig

    def __init__(self, config: AvatarConfig) -> None:
        self.config = config

    @cached_property
    def base_folder(self) -> Path:
        # The env-based settings.avatar_folder (AVATAR_FOLDER) overrides the
        # bot-config page value, since the path is tied to the container's
        # volume mount and should not depend on Nextcloud content.
        folder = settings.avatar_folder or self.config.avatar_folder
        base_folder = Path(folder)
        if not base_folder.exists():
            base_folder.mkdir(parents=True)

        return base_folder

    def stored_avatar(self, username: str) -> Optional[Path]:
        """Path of the JPEG the worker stored for `username`, if there is one.

        Usernames containing path separators never resolve, so the lookup
        cannot leave the avatar folder.
        """
        if not self._safe_name(username) or self.is_placeholder(username):
            return None
        path = self._folder() / f"{username}.jpg"
        return path if path.is_file() else None

    @staticmethod
    def _safe_name(username: str) -> bool:
        return bool(username) and not any(c in username for c in ("/", "\\", ".."))

    def _folder(self) -> Path:
        return Path(settings.avatar_folder or self.config.avatar_folder)

    def _placeholder_marker(self, username: str) -> Path:
        """Sidecar file recording that the stored image is only a placeholder."""
        return self._folder() / "originals" / f"{username}.placeholder"

    def is_placeholder(self, username: str) -> bool:
        """Whether the worker found only a generated placeholder for the user."""
        return self._safe_name(username) and self._placeholder_marker(username).exists()

    def _mark_placeholder(self, username: str, placeholder: bool) -> None:
        marker = self._placeholder_marker(username)
        try:
            if placeholder:
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.touch()
            else:
                marker.unlink(missing_ok=True)
        except OSError as e:
            logger.warning("Could not update avatar marker for %s: %s", username, e)

    def fetch_images(self, nc_users: NCUserList):
        logger.debug("Fetching missing avatar images")
        for user in nc_users.get_enabled_users():
            self.fetch_avatar(user)

    def fetch_avatar(self, user: NCUser):
        username = user.username
        # username == nextcloud username == authentik uid
        avatar_path_jpg = self.base_folder / f"{username}.jpg"
        avatar_path_dot_jpg = self.base_folder / f"{username.replace('_', '.')}.jpg"
        original_path = self._original_path(username)

        # Always fetch the raw avatar from the configured source
        result = self._fetch_raw_avatar(username)
        if result is None:
            logger.warning(
                "No avatar found for user %s in any configured source", username
            )
            return

        # Recorded before the unchanged-check below, so files stored before
        # placeholders were detected get their marker on the next run too.
        self._mark_placeholder(username, result.is_placeholder)

        # Compare with the previously stored original to avoid
        # needless JPEG re-encoding (which degrades quality over time)
        if self._original_is_unchanged(original_path, result.content):
            logger.debug(
                "Avatar original for %s unchanged, skipping JPEG regeneration",
                username,
            )
            return

        # Store the new original bytes
        original_path.parent.mkdir(parents=True, exist_ok=True)
        write_atomically(original_path, result.content)

        # Collect all extra names the avatar should also be saved under
        extra_names = list(result.extra_names)
        if user.authentik_username and user.authentik_username not in extra_names:
            extra_names.append(user.authentik_username)

        try:
            self._save_as_jpeg(result.content, avatar_path_jpg)

            # save to dot_jpg path only if it's different from the primary path
            if avatar_path_jpg != avatar_path_dot_jpg:
                self._save_as_jpeg(result.content, avatar_path_dot_jpg)

            # save to any extra filenames (e.g. authentik username)
            for extra_name in extra_names:
                extra_path = self.base_folder / f"{extra_name}.jpg"
                if extra_path != avatar_path_jpg:
                    logger.debug(
                        "Saving avatar for %s also as %s", username, extra_name
                    )
                    self._save_as_jpeg(result.content, extra_path)
        except Exception as e:
            logger.error("Error converting avatar image for %s: %s", username, e)

    @staticmethod
    def _save_as_jpeg(content: bytes, path: Path) -> None:
        """Convert raw image bytes to JPEG and write them to `path`."""
        write_atomically(path, to_jpeg(content))

    def _original_path(self, username: str) -> Path:
        """Return the path where the raw original image bytes are stored."""
        return self.base_folder / "originals" / f"{username}.bin"

    @staticmethod
    def _image_ahash(content: bytes) -> Optional[str]:
        """Compute a 16x16 average hash for perceptual comparison."""
        try:
            img = (
                Image.open(BytesIO(content))
                .convert("L")
                .resize((16, 16), Image.LANCZOS)
            )
            pixels = list(img.getdata())
            avg = sum(pixels) // len(pixels)
            return "".join("1" if p >= avg else "0" for p in pixels)
        except Exception:
            return None

    @staticmethod
    def _original_is_unchanged(original_path: Path, new_content: bytes) -> bool:
        """Return True if the fetched original matches the stored original.

        Uses a fast SHA-256 comparison first. If bytes differ (e.g. JPEG
        re-encoded with different parameters but same visual content), falls
        back to a perceptual average-hash comparison tolerant to minor
        compression artifacts.
        """
        if not original_path.exists():
            return False
        try:
            stored_content = original_path.read_bytes()
            if (
                hashlib.sha256(stored_content).digest()
                == hashlib.sha256(new_content).digest()
            ):
                return True

            stored_hash = AvatarFetcher._image_ahash(stored_content)
            new_hash = AvatarFetcher._image_ahash(new_content)
            if stored_hash is None or new_hash is None:
                return False

            hamming = sum(1 for a, b in zip(stored_hash, new_hash) if a != b)
            return hamming <= 8
        except OSError:
            return False

    def _fetch_raw_avatar(self, username: str) -> Optional[AvatarResult]:
        """Try each configured avatar source in order.

        The first real photo wins. A generated placeholder does not end the
        search (Nextcloud hands one out for everybody, so it would otherwise
        hide a photo in authentik) and is returned only when no source has a
        real one.
        """
        placeholder: Optional[AvatarResult] = None
        for source in self.config.avatar_sources:
            result = self._fetch_from_source(source, username)
            if result is None:
                continue
            if result.is_placeholder:
                placeholder = placeholder or result
                continue
            logger.debug("Fetched avatar for %s from source '%s'", username, source)
            return result
        return placeholder

    def _fetch_from_source(self, source: str, username: str) -> Optional[AvatarResult]:
        """Dispatch avatar fetching to the appropriate provider method."""
        if source == "nextcloud":
            return self._fetch_from_nextcloud(username)
        elif source == "authentik":
            return self._fetch_from_authentik(username)
        else:
            logger.warning("Unknown avatar source '%s', skipping", source)
            return None

    def _fetch_from_nextcloud(self, username: str) -> Optional[AvatarResult]:
        """Fetch avatar bytes from Nextcloud. Returns None if unavailable."""
        if not settings.nextcloud.base_url:
            logger.debug(
                "Nextcloud base_url not configured, skipping nextcloud avatar source"
            )
            return None

        try:
            response = requests.get(
                f"{settings.nextcloud.base_url}{self.NEXTCLOUD_AVATAR_URL.format(username=username)}",
                auth=(
                    settings.nextcloud.admin_username,
                    settings.nextcloud.admin_password,
                ),
                headers={"OCS-APIRequest": "true"},
                timeout=self.REQUEST_TIMEOUT,
            )
            response.raise_for_status()

            content_type = response.headers.get("Content-Type", "")
            if not content_type.startswith("image/"):
                logger.debug(
                    "Nextcloud returned non-image content-type '%s' for user %s, skipping",
                    content_type,
                    username,
                )
                return None

            if not response.content:
                return None
            # Nextcloud generates an initials avatar for users who uploaded
            # none and says so in this header ("0" = generated).
            generated = response.headers.get("X-NC-IsCustomAvatar") == "0"
            return AvatarResult(
                content=response.content, extra_names=[], is_placeholder=generated
            )
        except Exception as e:
            logger.warning(
                "Failed to fetch avatar from Nextcloud for user %s: %s", username, e
            )
            return None

    def _fetch_from_authentik(self, username: str) -> Optional[AvatarResult]:
        """Fetch avatar bytes from authentik by looking up the user via their uid field
        (which maps to the Nextcloud username). Returns None if unavailable.

        The converted avatar is saved under the uid-based filename (primary) and also
        under the authentik username field as an additional copy.
        """
        if not settings.auth.authentik_base_url:
            logger.debug(
                "authentik_base_url not configured, skipping authentik avatar source"
            )
            return None

        if not settings.auth.authentik_token:
            logger.debug(
                "authentik_token not configured, skipping authentik avatar source"
            )
            return None

        try:
            headers = {
                "Authorization": f"Bearer {settings.auth.authentik_token}",
                "Accept": "application/json",
            }

            # The Nextcloud username equals the authentik uid field
            response = requests.get(
                f"{settings.auth.authentik_base_url}{self.AUTHENTIK_USERS_URL}",
                headers=headers,
                params={"uuid": username},
            )
            response.raise_for_status()

            data = response.json()
            results = data.get("results", [])
            if not results:
                logger.debug("No authentik user found for uid %s", username)
                return None

            user = results[0]

            avatar_url = user.get("avatar")
            if not avatar_url:
                logger.debug(
                    "No avatar URL in authentik user object for uid %s", username
                )
                return None

            if avatar_url.startswith("data:image"):
                # Inline base64 data URL: data:image/<type>;base64,<data>
                header, _, _ = avatar_url.partition(",")
                if "svg" in header:
                    logger.debug(
                        "authentik returned an SVG avatar for uid %s, skipping "
                        "(unsupported by Pillow)",
                        username,
                    )
                    return None

                try:
                    _, encoded = avatar_url.split(",", 1)
                    image_content = base64.b64decode(encoded)
                except Exception as e:
                    logger.debug(
                        "Failed to decode data:image URL for uid %s: %s", username, e
                    )
                    return None

                if not image_content:
                    return None
            elif avatar_url.startswith("http"):
                avatar_response = requests.get(avatar_url, headers=headers)
                avatar_response.raise_for_status()

                content_type = avatar_response.headers.get("Content-Type", "")
                if not content_type.startswith("image/") or "svg" in content_type:
                    logger.debug(
                        "authentik returned non-raster content-type '%s' for uid %s, skipping",
                        content_type,
                        username,
                    )
                    return None

                if not avatar_response.content:
                    return None

                image_content = avatar_response.content
            else:
                logger.debug(
                    "Unrecognised avatar URL scheme for uid %s, skipping", username
                )
                return None

            # Collect extra filenames: save under the authentik username as well,
            # if it differs from the uid (= Nextcloud username)
            extra_names: List[str] = []
            authentik_username = user.get("username")
            if authentik_username and authentik_username != username:
                extra_names.append(authentik_username)

            return AvatarResult(
                content=image_content,
                extra_names=extra_names,
                is_placeholder=AUTHENTIK_DEFAULT_AVATAR_MARKER in avatar_url,
            )
        except Exception as e:
            logger.warning(
                "Failed to fetch avatar from authentik for uid %s: %s", username, e
            )
            return None
