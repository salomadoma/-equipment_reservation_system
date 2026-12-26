"""Собрать ZIP Cloud Functions из разрешённого списка файлов."""
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]


def build(output=None):
    output = Path(output) if output else ROOT / 'dist/cavt-functions.zip'
    output.parent.mkdir(parents=True, exist_ok=True)
    files = []
    for directory in ('api', 'bot', 'cloud'):
        files.extend(path for path in (ROOT / directory).rglob('*.py') if '__pycache__' not in path.parts)
    files.extend((ROOT / 'web').glob('*.html'))
    files.extend((ROOT / 'web').glob('*.css'))
    files.extend((ROOT / 'web').glob('*.js'))
    files.append(ROOT / 'data/equipment.json')
    requirements = (ROOT / 'requirements.txt').read_text(encoding='utf-8').strip() + '\n'
    requirements += '\n'.join(line for line in (ROOT / 'requirements-cloud.txt').read_text(encoding='utf-8').splitlines()
                              if line.strip() and not line.startswith('-r')) + '\n'
    with ZipFile(output, 'w', ZIP_DEFLATED) as archive:
        for path in sorted(files):
            archive.write(path, path.relative_to(ROOT).as_posix())
        archive.writestr('requirements.txt', requirements)
    return output


if __name__ == '__main__':
    print(build())
