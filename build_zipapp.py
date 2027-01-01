"""Build the standalone CLI with its licence and without checkout artifacts."""

from pathlib import Path
import shutil
import sys
import tempfile
import zipapp


def build(output: Path) -> None:
    root = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        package = stage / "wavcues"
        package.mkdir()
        for module in (root / "src" / "wavcues").glob("*.py"):
            shutil.copyfile(module, package / module.name)
        shutil.copyfile(root / "LICENSE", stage / "LICENSE")
        output.parent.mkdir(parents=True, exist_ok=True)
        zipapp.create_archive(stage, output, main="wavcues.cli:run")


if __name__ == "__main__":
    build(Path(sys.argv[1]))
