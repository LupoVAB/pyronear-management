"""Avvia un servizio e lo riavvia quando cambia l'elenco delle telecamere.

uso: supervisore.py [--attendi-telecamere] [--ritardo S] -- comando...
Evita di dare il controllo di Docker alla pagina web: basta il file condiviso.
"""
import argparse
import json
import signal
import subprocess
import sys
import time
from pathlib import Path

CREDENZIALI = Path("/usr/src/app/data/credentials.json")


def leggi() -> bytes:
    try:
        return CREDENZIALI.read_bytes()
    except FileNotFoundError:
        return b"{}"


def vuoto(dati: bytes) -> bool:
    try:
        return not json.loads(dati)
    except ValueError:
        return True


def chiudi(p: subprocess.Popen) -> None:
    p.terminate()
    try:
        p.wait(20)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()


def main() -> int:
    a = argparse.ArgumentParser()
    a.add_argument("--attendi-telecamere", action="store_true")
    a.add_argument("--ritardo", type=float, default=0)
    a.add_argument("comando", nargs="+")
    o = a.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    avvisato = False
    while True:
        dati = leggi()
        if o.attendi_telecamere and vuoto(dati):
            if not avvisato:
                print("Nessuna telecamera configurata: in attesa", flush=True)
                avvisato = True
            time.sleep(3)
            continue
        avvisato = False
        p = subprocess.Popen(o.comando)
        try:
            while p.poll() is None and leggi() == dati:
                time.sleep(3)
            if p.poll() is not None:
                return p.returncode or 1  # Docker riavvia il contenitore
            print("Elenco telecamere cambiato: riavvio", flush=True)
        finally:
            if p.poll() is None:
                chiudi(p)
        time.sleep(o.ritardo)


if __name__ == "__main__":
    sys.exit(main())
