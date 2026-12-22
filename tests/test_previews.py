import base64
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent"))
import encore_agent  # noqa: E402
from backend import previews  # noqa: E402


class PreviewTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(os.path.realpath(self.tmp.name))
        self.root = self.home / "site"
        self.root.mkdir()
        tools = encore_agent.Tools({"roots": [str(self.home)]})
        self.assertTrue(tools)

        async def call(device, tool, args, *, cwd, **kwargs):
            try:
                output, display = getattr(tools, tool)(args, cwd)
                return {"ok": True, "output": output, "display": display}
            except encore_agent.ToolError as exc:
                return {"ok": False, "output": f"Error: {exc}", "display": {}}
        p = patch.object(previews.devices, "call", call)
        p.start()
        self.addCleanup(p.stop)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    async def build(self, path="index.html"):
        return await previews.build(1, str(self.root), path)

    def embedded(self, text):
        return [base64.b64decode(x).decode() for x in re.findall(r"base64,([A-Za-z0-9+/=]+)", text)]

    async def test_includes_local_css_and_scripts(self):
        self.write("pages/index.html", '<link rel="stylesheet" href="../css/a.css?v=2">\n<link rel=icon href=x.ico>\n'
                                       "<script defer src='/js/a.js'></script><img src=logo.svg><p>  | kept</p>")
        self.write("css/a.css", '@import "b.css";\nbody { color: red }')
        self.write("css/b.css", "p { margin: 0 }")
        self.write("js/a.js", 'import { x } from "./b.js";\nx();')
        self.write("js/b.js", 'import "./a.js";\nexport const x = 1;')
        self.write("pages/logo.svg", "<svg/>")
        page = await self.build("pages/index.html")
        css, js, svg = self.embedded(page["code"])
        self.assertIn("body { color: red }", css)
        self.assertEqual(self.embedded(css), ["p { margin: 0 }"])
        self.assertIn("export const x = 1;", self.embedded(js)[0])
        self.assertEqual(svg, "<svg/>")
        self.assertIn("<script defer src=\"data:text/javascript", page["code"])
        self.assertIn("<link rel=icon href=x.ico>", page["code"])
        self.assertTrue(page["code"].endswith("<p>  | kept</p>"))
        self.assertEqual((page["path"], page["missing"], page["web"]), ("pages/index.html", ["./a.js"], False))

    async def test_private_files_are_never_included(self):
        (self.home / "secret.css").write_text("SECRET")
        (self.home / "id_rsa").write_text("SECRET")
        self.write(".env", "SECRET")
        os.symlink(self.home / "secret.css", self.root / "link.css")
        links = ["../secret.css", "../id_rsa", ".env", "link.css", "%2e%2e/secret.css", str(self.home / "secret.css"), "file:///etc/passwd"]
        self.write("index.html", "".join(f'<link rel=stylesheet href="{x}"><script src="{x}"></script><img src="{x}">' for x in links))
        page = await self.build()
        self.assertEqual(self.embedded(page["code"]), [])
        self.assertNotIn("SECRET", page["code"])
        for path in ("../page.html", "../id_rsa", ".env"):
            (self.home / "page.html").write_text("SECRET")
            with self.assertRaises(ValueError):
                await self.build(path)

    async def test_css_opens_the_page_it_belongs_to(self):
        self.write("index.html", '<link rel="stylesheet" href="css/a.css">')
        self.write("css/a.css", "a{}")
        self.assertEqual((await self.build("css/a.css"))["path"], "index.html")
        (self.root / "index.html").unlink()
        with self.assertRaises(ValueError):
            await self.build("css/a.css")

    async def test_long_files_missing_files_and_web_links(self):
        body = "\n".join(f"<p>{n}</p>" for n in range(4500))
        self.write("index.html", '<link rel=stylesheet href="a.css"><link rel=stylesheet href="min.css"><img src="photo.png">\n' + body)
        self.write("a.css", '@import url("https://fonts.example/x.css");')
        self.write("min.css", "a{}" * 1000)
        page = await self.build()
        self.assertTrue(page["code"].endswith(body))
        self.assertEqual((page["missing"], page["web"]), (["min.css", "photo.png"], True))
        with patch.object(previews, "MAX_CHARS", 1000), self.assertRaises(ValueError):
            await self.build()


if __name__ == "__main__":
    unittest.main()
