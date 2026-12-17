"""Snapshots SQLite cohérents et restauration vers un nouveau fichier."""
import os
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile


def copier(source, cible):
    source, cible = Path(source).resolve(strict=True), Path(cible)
    if cible.exists():
        raise FileExistsError(cible)
    with NamedTemporaryFile(dir=cible.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src, closing(sqlite3.connect(tmp)) as dst:
            src.backup(dst)
            if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("Sauvegarde SQLite invalide")
            if not dst.execute("PRAGMA table_info(produits)").fetchall():
                raise ValueError("Catalogue absent")
        os.link(tmp, cible)
    finally:
        tmp.unlink(missing_ok=True)


def sauvegarder(source):
    source = Path(source)
    dossier = source.parent / "sauvegardes"
    dossier.mkdir(exist_ok=True)
    cible = dossier / f"{source.name}-{date.today()}.db"
    if not cible.exists():
        try:
            copier(source, cible)
        except FileExistsError:
            pass  # Un autre processus a terminé la copie.
    return cible


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Restauration SQLite sans écrasement")
    parser.add_argument("source")
    parser.add_argument("destination")
    args = parser.parse_args()
    copier(args.source, args.destination)
