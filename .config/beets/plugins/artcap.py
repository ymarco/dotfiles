"""artcap: guarantee that embedded cover art is never huge.

Hooks beets' `write` event, which every tag write goes through, including
embedart (auto and `beet embedart -f/-u`) and convert's embed. Any image
being written that exceeds `maxwidth` px on its long side, exceeds
`max_filesize` bytes, or is not a JPEG gets downscaled and re-encoded as a
JPEG under the cap before it hits the file.

It also checks the art that is already embedded in files as they are
imported (art inside the source mp3s, which beets would otherwise keep
untouched), and it adds a command:

    beet artcap [QUERY]         # report items whose embedded art is over the cap
    beet artcap --fix [QUERY]   # shrink it in place

Config (defaults shown):

    artcap:
        maxwidth: 1200          # long-edge cap, px
        max_filesize: 204800    # bytes
        quality: 88             # starting JPEG quality; lowered until it fits
        min_quality: 60         # below this, shrink dimensions instead
        on_import: yes          # check pre-existing embedded art on import
"""

from __future__ import annotations

import io

from beets import config, ui
from beets.plugins import BeetsPlugin
from beets.util import displayable_path
from mediafile import Image as MFImage
from mediafile import MediaFile

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None


class ArtCapPlugin(BeetsPlugin):
    def __init__(self):
        super().__init__()
        self.config.add(
            {
                "maxwidth": 1200,
                "max_filesize": 200 * 1024,
                "quality": 88,
                "min_quality": 60,
                "on_import": True,
            }
        )
        if Image is None:
            self._log.error("Pillow not importable; artcap is DISABLED")
            return
        # 600-dpi LP scans are ~55 MP; never let Pillow's bomb guard abort
        # an import (fetchart's resizer shares this process-global limit).
        Image.MAX_IMAGE_PIXELS = None

        self.register_listener("write", self.on_write)
        if self.config["on_import"].get(bool):
            self.register_listener("item_imported", self.on_item_imported)
            self.register_listener("album_imported", self.on_album_imported)

    # ---- core -----------------------------------------------------------

    @property
    def _maxw(self) -> int:
        return self.config["maxwidth"].get(int)

    @property
    def _maxb(self) -> int:
        return self.config["max_filesize"].get(int)

    def needs_fix(self, data: bytes) -> str | None:
        """Return a reason string if `data` violates the cap, else None."""
        if len(data) > self._maxb:
            return f"{len(data) // 1024} KB > {self._maxb // 1024} KB"
        try:
            with Image.open(io.BytesIO(data)) as im:
                if max(im.size) > self._maxw:
                    return f"{im.size[0]}x{im.size[1]} > {self._maxw}px"
                if im.format != "JPEG":
                    return f"format {im.format}"
        except Exception as exc:
            return f"unreadable ({exc})"
        return None

    def shrink(self, data: bytes) -> bytes:
        maxw, maxb = self._maxw, self._maxb
        q0 = self.config["quality"].get(int)
        qmin = self.config["min_quality"].get(int)

        im = Image.open(io.BytesIO(data))
        if im.format == "JPEG":
            im.draft("RGB", (maxw, maxw))  # fast DCT-domain downscale
        if im.mode in ("RGBA", "LA", "PA") or (
            im.mode == "P" and "transparency" in im.info
        ):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.getchannel("A"))
            im = bg
        elif im.mode != "RGB":
            im = im.convert("RGB")

        side = maxw
        while True:
            cur = im.copy()
            cur.thumbnail((side, side), Image.Resampling.LANCZOS)
            lo, hi, best = qmin, q0, None
            while lo <= hi:  # binary search for highest quality that fits
                q = (lo + hi) // 2
                buf = io.BytesIO()
                cur.save(buf, "JPEG", quality=q, optimize=True)
                if buf.tell() <= maxb:
                    best, lo = buf.getvalue(), q + 1
                else:
                    hi = q - 1
            if best is not None or side <= 300:
                if best is None:
                    buf = io.BytesIO()
                    cur.save(buf, "JPEG", quality=qmin, optimize=True)
                    best = buf.getvalue()
                return best
            side = int(side * 0.85)

    def fix_images(self, images, where: str) -> tuple[list, bool]:
        out, changed = [], False
        for img in images or []:
            reason = self.needs_fix(img.data)
            if reason:
                new = self.shrink(img.data)
                self._log.info(
                    "shrinking cover in {} ({}): {} KB -> {} KB",
                    where,
                    reason,
                    len(img.data) // 1024,
                    len(new) // 1024,
                )
                img = MFImage(data=new, desc=img.desc, type=img.type)
                changed = True
            out.append(img)
        return out, changed

    # ---- hooks ----------------------------------------------------------

    def on_write(self, item, path, tags):
        if tags.get("images"):
            tags["images"], _ = self.fix_images(
                tags["images"], displayable_path(path)
            )

    def check_item(self, item, fix: bool = True) -> bool:
        """Check the art embedded in item's file; fix it if asked.
        Return True if it was (or would be) changed."""
        try:
            images = MediaFile(item.path).images
        except Exception as exc:
            self._log.warning(
                "cannot read {}: {}", displayable_path(item.path), exc
            )
            return False
        bad = [self.needs_fix(i.data) for i in images]
        if not any(bad):
            return False
        if fix:
            # Write directly: going through item.try_write() would re-enter
            # this plugin's own `write` handler from inside another of its
            # handlers, which beets' plugin log wrapper does not allow.
            fixed, _ = self.fix_images(images, displayable_path(item.path))
            try:
                mf = MediaFile(item.path, id3v23=config["id3v23"].get(bool))
                mf.images = fixed
                mf.save()
            except Exception as exc:
                self._log.error(
                    "cannot write {}: {}", displayable_path(item.path), exc
                )
                return False
            if item.id is not None:
                item.mtime = item.current_mtime()
                item.store()
        else:
            for img, why in zip(images, bad):
                if why:
                    ui.print_(
                        f"{displayable_path(item.path)}\t"
                        f"{len(img.data) // 1024} KB\t{why}"
                    )
        return True

    def on_item_imported(self, lib, item):
        self.check_item(item)

    def on_album_imported(self, lib, album):
        for item in album.items():
            self.check_item(item)

    # ---- command --------------------------------------------------------

    def commands(self):
        cmd = ui.Subcommand(
            "artcap", help="find (or --fix) embedded cover art over the cap"
        )
        cmd.parser.add_option(
            "--fix", action="store_true", help="shrink offending art in place"
        )

        def func(lib, opts, args):
            n = 0
            for item in lib.items(args):
                n += self.check_item(item, fix=opts.fix)
            verb = "fixed" if opts.fix else "over the cap"
            ui.print_(f"artcap: {n} item(s) {verb}")

        cmd.func = func
        return [cmd]
