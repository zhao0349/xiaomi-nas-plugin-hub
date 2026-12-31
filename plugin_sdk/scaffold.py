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

    # Validate the complete scaffold before writing into the author's directory.
    with tempfile.TemporaryDirectory() as scratch:
        stage = Path(scratch)
        json_file(stage / "plugin.json", {
            "id": args.id, "name": name, "summary": "按关键词查找常见文件格式。",
            "category": "files", "pluginId": args.plugin_id, "port": args.port, "version": "0.1.0",
            "author": args.author, "source": args.source, "license": "GPL-3.0-only",
            "minHubVersion": sdk.joinpath("MIN_HUB_VERSION").read_text(encoding="ascii").strip(),
            "architecture": "any",
        })
        (stage / "LICENSE").write_bytes(default_license.read_bytes())
        (stage / "icon.png").write_bytes(template.joinpath("icon.png").read_bytes())
        (stage / ".gitignore").write_bytes(template.joinpath("gitignore.txt").read_bytes())
        sdk_version = sdk.joinpath("VERSION").read_text(encoding="ascii").strip()
        workflows = stage / ".github" / "workflows"
        workflows.mkdir(parents=True)
        workflow = template.joinpath("release.yml.tmpl").read_text(encoding="utf-8")
        (workflows / "release.yml").write_text(
            workflow.replace("__SDK_VERSION__", sdk_version), encoding="utf-8"
        )
        readme = template.joinpath("README.md.tmpl").read_text(encoding="utf-8")
        backend_hint = "查询由 `backend/app.py` 处理。" if args.template == "wsgi" else "查询在浏览器中完成。"
        (stage / "README.md").write_text(readme.format(name=name, source=args.source, backend=backend_hint),
                                         encoding="utf-8")
        ui = stage / "ui"
        ui.mkdir()
        html = template.joinpath("index.html").read_text(encoding="utf-8")
        (ui / "index.html").write_text(html.replace("__PROJECT_NAME__", escape(name)), encoding="utf-8")
        (ui / "app.js").write_bytes(template.joinpath(args.template + ".js").read_bytes())
        if args.template == "wsgi":
            backend = stage / "backend"
            backend.mkdir()
            (backend / "app.py").write_bytes(template.joinpath("app.py").read_bytes())
        project_manifest(stage)

        project.mkdir(parents=True, exist_ok=True)
        for source in sorted(stage.rglob("*")):
            dest = project / source.relative_to(stage)
            if source.is_dir():
                dest.mkdir()
            else:
                with source.open("rb") as reader, dest.open("xb") as writer:
                    shutil.copyfileobj(reader, writer)
