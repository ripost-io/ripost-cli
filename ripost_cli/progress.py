"""
Affichage de l'avancement : une ligne animée qui se réécrit au lieu d'une
ligne par étape.

    with progress.spinner("Préparation de la préproduction") as task:
        task.update("Installation des modules…")   # l'étape précédente est cochée
    with progress.bar("Téléchargement du code", total=86) as task:
        task.advance(bytes_read)                   # octets reçus
        task.step()                                # une partie de plus

Hors terminal (commande lancée par un agent, sortie redirigée), rien ne
s'anime : chaque étape est écrite une fois, sur sa propre ligne, pour que les
journaux restent lisibles. NO_COLOR coupe les couleurs, RIPOST_PLAIN=1
coupe l'animation.
"""
import atexit
import os
import shutil
import sys
import threading
import time

FRAME_SECONDS = 0.08
SPINNER_UNICODE = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPINNER_ASCII = "|/-\\"
# Débit lissé : fenêtre glissante des dernières secondes
RATE_WINDOW_SECONDS = 3.0


def _supports_unicode(stream) -> bool:
    try:
        "━╸⠋✓✗".encode(stream.encoding or "ascii")
        return True
    except (LookupError, UnicodeEncodeError):
        return False


def _enable_windows_ansi() -> None:
    """Console Windows : active l'interprétation des séquences ANSI"""
    if os.name == "nt":
        os.system("")


def animated(stream=None) -> bool:
    """Vrai si la sortie est un terminal où l'on peut réécrire la ligne"""
    stream = stream or sys.stdout
    if os.environ.get("RIPOST_PLAIN") or os.environ.get("TERM") == "dumb":
        return False
    return hasattr(stream, "isatty") and stream.isatty()


class _Style:
    def __init__(self, stream):
        self.color = animated(stream) and not os.environ.get("NO_COLOR")
        self.unicode = _supports_unicode(stream)

    def paint(self, code: str, text: str) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if self.color else text

    def dim(self, text):
        return self.paint("2", text)

    def accent(self, text):
        return self.paint("36", text)

    def ok(self, text):
        return self.paint("32", text)

    def bad(self, text):
        return self.paint("31", text)

    @property
    def tick(self):
        return "✓" if self.unicode else "ok"

    @property
    def cross(self):
        return "✗" if self.unicode else "x"


def format_bytes(count: float) -> str:
    """1536 -> « 1,5 Ko » (unités françaises, virgule décimale)"""
    for unit in ("o", "Ko", "Mo", "Go"):
        if count < 1024 or unit == "Go":
            text = f"{count:.0f}" if unit == "o" else f"{count:.1f}"
            return f"{text.replace('.', ',')} {unit}"
        count /= 1024


def format_duration(seconds: float) -> str:
    """75 -> « 1 min 15 s »"""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} min {seconds:02d} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min"


class _Live:
    """Ligne réécrite par un fil d'animation ; écrite une fois hors terminal"""

    def __init__(self, label: str, stream=None):
        self.stream = stream or sys.stdout
        self.style = _Style(self.stream)
        self.live = animated(self.stream)
        self.label = label
        self.started = time.monotonic()
        self.step_started = self.started
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._frame = 0
        self._closed = False

    # -- cycle de vie -------------------------------------------------------
    def __enter__(self):
        if self.live:
            _enable_windows_ansi()
            self._write("\x1b[?25l")  # curseur masqué pendant l'animation
            atexit.register(self._restore_cursor)
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        else:
            self._plain(self._plain_start())
        return self

    def __exit__(self, kind, error, trace):
        if kind is None:
            self.done()
        elif kind is KeyboardInterrupt:
            self._close(None)
        else:
            self.fail()
        return False

    def done(self, message: str = None) -> None:
        self._close(self.style.ok(self.style.tick) + " " + (message or self._done_text()))

    def fail(self, message: str = None) -> None:
        self._close(self.style.bad(self.style.cross) + " " + (message or self.label))

    def _close(self, final_line) -> None:
        if self._closed:
            return
        self._closed = True
        if not self.live:
            if final_line and self._plain_done():
                self._plain(self._plain_done())
            return
        self._stop.set()
        if self._thread:
            self._thread.join()
        with self._lock:
            self._write("\r\x1b[2K" + (final_line + "\n" if final_line else ""))
            self._restore_cursor()

    def print(self, text: str) -> None:
        """Écrit une ligne au-dessus de la ligne animée"""
        if not self.live:
            self._plain(text)
            return
        with self._lock:
            self._write("\r\x1b[2K" + text + "\n")
            self._draw()

    # -- rendu --------------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.wait(FRAME_SECONDS):
            with self._lock:
                self._frame += 1
                self._draw()

    def _draw(self) -> None:
        width = shutil.get_terminal_size((80, 20)).columns - 1
        self._write("\r\x1b[2K" + self._fit(self._render(), width))

    def _spinner(self) -> str:
        frames = SPINNER_UNICODE if self.style.unicode else SPINNER_ASCII
        return _Sized(self.style.accent(frames[self._frame % len(frames)]), 1)

    def _fit(self, parts, width: int) -> str:
        """
        Assemble les morceaux (texte, style) sans dépasser la largeur : une
        ligne qui passe à la suivante ne se réécrit plus. Les morceaux de
        fin (statistiques) tombent en premier.
        """
        parts = [p for p in parts if p[0]]
        while len(parts) > 1 and sum(len(t) for t, _ in parts) > width:
            parts.pop()
        text = "".join(t if style is None else style(t) for t, style in parts)
        plain_length = sum(len(t) for t, _ in parts)
        if plain_length > width and len(parts) == 1:
            raw = parts[0][0][:max(width - 1, 1)] + "…"
            text = raw if parts[0][1] is None else parts[0][1](raw)
        return text

    def _write(self, text: str) -> None:
        try:
            self.stream.write(text)
            self.stream.flush()
        except (OSError, ValueError):
            pass  # terminal fermé : rien à afficher

    def _restore_cursor(self) -> None:
        if self.live:
            self._write("\x1b[?25h")

    def _plain(self, text: str) -> None:
        if text:
            print(text, file=self.stream, flush=True)

    # -- à préciser par les variantes ---------------------------------------
    def _render(self):
        raise NotImplementedError

    def _plain_start(self) -> str:
        return self.label

    def _plain_done(self) -> str:
        return ""

    def _done_text(self) -> str:
        return self.label


class Spinner(_Live):
    """Attente sans mesure : animation, étape en cours, temps écoulé"""

    def update(self, label: str) -> None:
        """Nouvelle étape : la précédente est cochée et gardée à l'écran"""
        if label == self.label:
            return
        if not self.live:
            self.label = label
            self._plain(label)
            return
        with self._lock:
            elapsed = time.monotonic() - self.step_started
            self._write("\r\x1b[2K" + self.style.ok(self.style.tick) + " " + self.label
                        + (self.style.dim(f"  {format_duration(elapsed)}")
                           if elapsed >= 1 else "") + "\n")
            self.label = label
            self.step_started = time.monotonic()
            self._draw()

    def _render(self):
        elapsed = time.monotonic() - self.step_started
        return [(self._spinner(), None), (" " + self.label, None),
                (f"  {format_duration(elapsed)}" if elapsed >= 1 else "",
                 self.style.dim)]

    def _done_text(self) -> str:
        elapsed = time.monotonic() - self.step_started
        return self.label + (self.style.dim(f"  {format_duration(elapsed)}")
                             if elapsed >= 1 else "")


class Bar(_Live):
    """
    Avancement mesuré en parties (archives) ; à l'intérieur d'une partie,
    en octets quand le serveur annonce la taille.
    """

    def __init__(self, label: str, total: int, unit: str = "parties", stream=None):
        super().__init__(label, stream)
        self.total = max(total, 1)
        self.unit = unit
        self.count = 0
        self.received = 0
        self.part_size = None
        self.part_received = 0
        self._samples = [(self.started, 0)]

    def start_part(self, size=None) -> None:
        with self._lock:
            self.part_size = size
            self.part_received = 0

    def advance(self, byte_count: int) -> None:
        with self._lock:
            self.received += byte_count
            self.part_received += byte_count
            now = time.monotonic()
            self._samples.append((now, self.received))
            while len(self._samples) > 2 and now - self._samples[0][0] > RATE_WINDOW_SECONDS:
                self._samples.pop(0)

    def step(self) -> None:
        with self._lock:
            self.count = min(self.count + 1, self.total)
            self.part_size, self.part_received = None, 0

    def fraction(self) -> float:
        within = (min(self.part_received / self.part_size, 1.0)
                  if self.part_size else 0.0)
        return min((self.count + within) / self.total, 1.0)

    def _rate(self) -> float:
        (first_time, first_bytes), (last_time, last_bytes) = self._samples[0], self._samples[-1]
        span = last_time - first_time
        return (last_bytes - first_bytes) / span if span > 0.5 else 0.0

    def _bar(self, width: int) -> str:
        filled = self.fraction() * width
        full = int(filled)
        if self.style.unicode:
            head = "╸" if filled - full >= 0.5 and full < width else ""
            done, rest = "━" * full + head, "━" * (width - full - len(head))
        else:
            done, rest = "#" * full, "-" * (width - full)
        return self.style.accent(done) + self.style.dim(rest)

    def _render(self):
        columns = shutil.get_terminal_size((80, 20)).columns - 1
        stats = f"  {self.count}/{self.total}"
        if self.received:
            stats += f"  {format_bytes(self.received)}"
        rate = self._rate()
        if rate:
            stats += f"  {format_bytes(rate)}/s"
        percent = f"  {int(self.fraction() * 100):>3} %"
        head = f" {self.label}  "
        room = columns - 1 - len(head) - len(percent) - len(stats)
        bar_width = max(min(room, 30), 0)
        bar = self._bar(bar_width) if bar_width >= 8 else ""
        return [(self._spinner(), None), (head, None),
                # La barre compte pour sa largeur visible, pas ses couleurs
                (_Sized(bar, bar_width), None), (percent, None),
                (stats, self.style.dim)]

    def _plain_start(self) -> str:
        return f"{self.label} ({self.total} {self.unit})…"

    def _plain_done(self) -> str:
        return self._done_text()

    def _done_text(self) -> str:
        size = f", {format_bytes(self.received)}" if self.received else ""
        elapsed = time.monotonic() - self.started
        return (f"{self.label} : {self.total} {self.unit}{size}"
                + self.style.dim(f"  {format_duration(elapsed)}"))


class _Sized(str):
    """Texte coloré dont la longueur est sa largeur à l'écran"""

    def __new__(cls, text: str, width: int):
        instance = super().__new__(cls, text)
        instance.width = width
        return instance

    def __len__(self):
        return self.width


def spinner(label: str, stream=None) -> Spinner:
    return Spinner(label, stream)


def bar(label: str, total: int, unit: str = "parties", stream=None) -> Bar:
    return Bar(label, total, unit, stream)
