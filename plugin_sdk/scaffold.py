"""Create an editable extension project from the templates bundled with the CLI."""
from html import escape
from importlib import resources
from pathlib import Path
import shutil
import tempfile

from .cli import json_file, project_manifest


def init_project(args):
    project = args.project
    if project.is_symlink() or (project.exists() and (not project.is_dir() or any(project.iterdir()))):
        raise ValueError("Use a new or empty project directory")
    sdk = resources.files("plugin_sdk")
    template = sdk.joinpath("templates")
    default_license = sdk.joinpath("LICENSE")
    if not default_license.is_file():
        default_license = Path(__file__).resolve().parents[1] / "LICENSE"
    name = args.name or args.id
    media = args.template == "media"

    # Validate the complete scaffold before writing into the author's directory.
    with tempfile.TemporaryDirectory() as scratch:
        stage = Path(scratch)
        json_file(stage / "plugin.json", {
            "id": args.id, "name": name, "summary": "按关键词查找常见文件格式。",
            "category": "files", "pluginId": args.plugin_id, "port": args.port, "version": "0.1.0",
            "author": args.author, "source": args.source, "license": "GPL-3.0-only",
            "minHubVersion": sdk.joinpath("MIN_HUB_VERSION").read_text(encoding="ascii").strip(),
            "architecture": "any",
            **({"media": "media.file.v1", "minHubVersion": "1.6.2", "category": "media",
                "summary": "在授权目录中播放 MP4 或 MOV 合成测试片。"} if media else {}),
        })
        (stage / "LICENSE").write_bytes(default_license.read_bytes())
        (stage / "icon.png").write_bytes(template.joinpath("icon.png").read_bytes())
        (stage / ".gitignore").write_bytes(template.joinpath("gitignore.txt").read_bytes())
        # Only release builds carry a caller bound to the workflow on their own tag.
        caller = template.joinpath("release.yml")
        if caller.is_file():
            workflow = stage / ".github/workflows/release.yml"
            workflow.parent.mkdir(parents=True)
            workflow.write_bytes(caller.read_bytes())
        readme = template.joinpath("README.md.tmpl").read_text(encoding="utf-8")
        backend_hint = "查询由 `backend/app.py` 处理。" if args.template == "wsgi" else "查询在浏览器中完成。"
        if media:
            readme = ("# {name}\n\n用独立密钥签名打包。在 Hub 安装后，从局域网面板打开插件，"
                      "点击「管理原片目录授权」，仅授权存放 sample.mp4 或 sample.mov 的测试目录。"
                      "返回后选中对应的文件名，再点击「准备原片」。"
                      "本地 dev 仅预览界面。详见[开发指南](https://github.com/zhao0349/"
                      "xiaomi-nas-plugin-hub/blob/main/docs/EXTENSION_MEDIA.md)。\n")
        (stage / "README.md").write_text(readme.format(name=name, source=args.source, backend=backend_hint),
                                         encoding="utf-8")
        ui = stage / "ui"
        ui.mkdir()
        html = template.joinpath("media.html" if media else "index.html").read_text(encoding="utf-8")
        (ui / "index.html").write_text(html.replace("__PROJECT_NAME__", escape(name)), encoding="utf-8")
        (ui / "app.js").write_bytes(template.joinpath(args.template + ".js").read_bytes())
        if args.template in ("wsgi", "media"):
            backend = stage / "backend"
            backend.mkdir()
            (backend / "app.py").write_bytes(template.joinpath("media_app.py" if media else "app.py").read_bytes())
        project_manifest(stage)

        project.mkdir(parents=True, exist_ok=True)
        for source in sorted(stage.rglob("*")):
            dest = project / source.relative_to(stage)
            if source.is_dir():
                dest.mkdir()
            else:
                with source.open("rb") as reader, dest.open("xb") as writer:
                    shutil.copyfileobj(reader, writer)
