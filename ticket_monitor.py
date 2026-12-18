"""
ticket_monitor.py — Monitor de tickets osTicket com ícone na system tray
=========================================================================
- Ícone azul na barra de tarefas (junto ao relógio)
- Clique direito → menu com estado, pausar, verificar agora, abrir browser, sair
- Notificações Windows nativas clicáveis (abre o ticket no browser)
- Avisa também quando um ticket antigo é reaberto (volta à lista)
- Cor do ícone indica o estado: azul = OK, vermelho = erro, cinzento = pausa
- Opção "Arrancar com o Windows" no menu
- Som de alerta do Windows
- Credenciais e definições em config.json (nunca no código)
- Log em ticket_monitor.log (ao lado do .py / .exe)
- Compatível com PyInstaller (.exe)

REQUISITOS:
  pip install -r requirements.txt

UTILIZAÇÃO:
  1. Preenche o config.json com as tuas credenciais
  2. python ticket_monitor.py  (ou double-click no .exe)
"""

import time
import json
import os
import sys
import logging
from logging.handlers import RotatingFileHandler
import threading
import webbrowser
import winsound
import winreg
from dataclasses import dataclass
from datetime import datetime

import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageDraw
from pystray import Icon, Menu, MenuItem
from win11toast import notify as win11_notify


# ─────────────────────────────────────────────
#  PATHS — funciona tanto em .py como em .exe
# ─────────────────────────────────────────────
def _base_path() -> str:
    if getattr(sys, "frozen", False):   # a correr como .exe (PyInstaller)
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))

BASE_PATH   = _base_path()
CONFIG_FILE = os.path.join(BASE_PATH, "config.json")
STATE_FILE  = os.path.join(BASE_PATH, "seen_tickets.json")
LOG_FILE    = os.path.join(BASE_PATH, "ticket_monitor.log")


# ─────────────────────────────────────────────
#  LOGGING
# ─────────────────────────────────────────────
# Com --noconsole (.exe) não há consola: o log vai para ficheiro.
# Roda aos 1 MB e guarda 3 ficheiros antigos.
_handlers = [RotatingFileHandler(LOG_FILE, maxBytes=1_000_000,
                                 backupCount=3, encoding="utf-8")]
if sys.stderr is not None:           # a correr com consola (python ...)
    _handlers.append(logging.StreamHandler())
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=_handlers,
)
log = logging.getLogger(__name__)


# ─────────────────────────────────────────────
#  CARREGA config.json
# ─────────────────────────────────────────────
def load_config() -> dict:
    if not os.path.exists(CONFIG_FILE):
        raise FileNotFoundError(
            f"Ficheiro 'config.json' não encontrado em:\n{BASE_PATH}\n\n"
            f"Cria-o com o seguinte conteúdo:\n"
            f'{{\n'
            f'    "base_url": "https://a-tua-url.supportsystem.com",\n'
            f'    "username": "o_teu_utilizador",\n'
            f'    "password": "a_tua_password"\n'
            f'}}'
        )
    with open(CONFIG_FILE, encoding="utf-8") as f:
        creds = json.load(f)
    for field in ("base_url", "username", "password"):
        if not creds.get(field):
            raise ValueError(f"Campo '{field}' em falta ou vazio no config.json")

    base_url = creds["base_url"].rstrip("/")
    return {
        "base_url":    base_url,
        "login_url":   f"{base_url}/scp/login.php",
        "tickets_url": f"{base_url}/scp/tickets.php",
        "username":    creds["username"],
        "password":    creds["password"],

        "selectors": {
            "ticket_row": "tr:has(input[name='tids[]'])",
        },
        "login_fields": {
            "username_field": "userid",
            "password_field": "passwd",
        },

        # Opcionais no config.json (se não existirem, usa estes valores):
        # Intervalo entre verificações em segundos (120 = 2 minutos)
        "interval_seconds": int(creds.get("interval_seconds", 120)),

        # Filtro de prioridade — [] para notificar todas
        "notify_priorities": creds.get("notify_priorities", []),

        # Som: "default" = som do Windows | "C:/caminho/som.wav" | null = sem som
        "alert_sound": creds.get("alert_sound", "default"),
    }


# ─────────────────────────────────────────────
#  MODELO
# ─────────────────────────────────────────────
@dataclass
class Ticket:
    id: str        # ID interno (checkbox value) — usado para detetar duplicados
    number: str    # Número visível (ex: 972963)
    title: str
    date: str = ""
    user: str = ""
    priority: str = ""

    def __hash__(self):  return hash(self.id)
    def __eq__(self, o): return isinstance(o, Ticket) and self.id == o.id


class FetchError(Exception):
    """Falha ao obter a lista de tickets (rede, sessão, servidor)."""


# ─────────────────────────────────────────────
#  MONITOR
# ─────────────────────────────────────────────
class TicketMonitor:
    def __init__(self, config: dict):
        self.cfg     = config
        self.session = requests.Session()
        self.session.headers["User-Agent"] = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
        # Sem ficheiro de estado = primeira execução: a 1.ª verificação
        # só marca os tickets como vistos, sem notificar.
        self.first_run = not os.path.exists(STATE_FILE)
        self.seen_ids: set[str] = set()
        # Tickets presentes na lista na última verificação (None = desconhecido).
        # Um ticket já visto que volta a aparecer = ticket reaberto.
        self.prev_present: set[str] | None = None
        self._load_state()
        self.logged_in = False

        # Impede que "Verificar agora" e o loop corram ao mesmo tempo
        self._lock = threading.Lock()

        # Estado partilhado com a tray (atualizado pelo loop)
        self.paused      = False
        self.last_check  = None   # datetime
        self.last_count  = 0
        self.status_text = "A iniciar..."
        self.tray_icon   = None   # preenchido no entry point
        self.state       = "ok"   # ok | error | paused — define a cor do ícone

    def _load_state(self):
        if not os.path.exists(STATE_FILE):
            return
        with open(STATE_FILE) as f:
            data = json.load(f)
        if isinstance(data, list):
            # Formato antigo: só a lista de vistos
            self.seen_ids = set(data)
        else:
            self.seen_ids = set(data.get("seen", []))
            if data.get("present") is not None:
                self.prev_present = set(data["present"])
        log.info(f"Estado carregado: {len(self.seen_ids)} tickets já vistos.")

    def _save_state(self):
        # Escreve num ficheiro temporário e só depois substitui,
        # para não corromper o estado se a app for fechada a meio.
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({
                "seen": sorted(self.seen_ids),
                "present": sorted(self.prev_present) if self.prev_present is not None else None,
            }, f)
        os.replace(tmp, STATE_FILE)

    # ── Atualização da tray ─────────────────────────────────────────────

    def _set_status(self, text: str, state: str = "ok"):
        self.status_text = text
        if state != self.state:
            self.state = state
            try:
                if self.tray_icon:
                    self.tray_icon.icon = create_tray_icon(state)
            except Exception:
                pass
        self._refresh_tray()

    def _refresh_tray(self):
        """Força o pystray a reler o menu e atualizar o texto de estado."""
        try:
            if self.tray_icon:
                self.tray_icon.update_menu()
        except Exception:
            pass

    # ── Login ───────────────────────────────────────────────────────────

    def login(self) -> bool:
        log.info("A fazer login...")
        try:
            resp = self.session.get(self.cfg["login_url"], timeout=15)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")

            # Constrói payload com TODOS os campos do form
            # (inclui __CSRFToken__, 'do', e outros hidden fields automaticamente)
            payload = {}
            for inp in soup.find_all("input"):
                name  = inp.get("name", "")
                itype = inp.get("type", "text")
                value = inp.get("value", "")
                if not name:
                    continue
                if name == self.cfg["login_fields"]["username_field"]:
                    payload[name] = self.cfg["username"]
                elif itype == "password" or name == self.cfg["login_fields"]["password_field"]:
                    payload[name] = self.cfg["password"]
                else:
                    payload[name] = value   # hidden fields (CSRF, etc.)

            resp = self.session.post(
                self.cfg["login_url"], data=payload,
                timeout=15, allow_redirects=True,
            )
            resp.raise_for_status()

            if "login.php" in resp.url.lower():
                self.logged_in = False
                self._set_status("❌ Login falhou — verifica o config.json", "error")
                log.warning("Login falhou — ainda em login.php.")
                return False

            self.logged_in = True
            log.info(f"Login bem-sucedido! ({resp.url})")
            return True

        except requests.RequestException as e:
            self.logged_in = False
            self._set_status("❌ Sem ligação ao osTicket — a tentar de novo...", "error")
            log.error(f"Erro de rede no login: {e}")
            return False

    # ── Scraping ────────────────────────────────────────────────────────

    def _get_tickets_page(self) -> requests.Response:
        try:
            resp = self.session.get(self.cfg["tickets_url"], timeout=15)
            resp.raise_for_status()
            return resp
        except requests.RequestException as e:
            raise FetchError(f"Erro ao obter tickets: {e}") from e

    def fetch_tickets(self) -> list[Ticket]:
        """Devolve a lista de tickets. Lança FetchError se não conseguir."""
        resp = self._get_tickets_page()

        if "login.php" in resp.url:
            log.warning("Sessão expirada — a fazer re-login...")
            if not self.login():
                raise FetchError("Re-login falhou.")
            resp = self._get_tickets_page()
            if "login.php" in resp.url:
                raise FetchError("Continua na página de login após re-login.")

        soup = BeautifulSoup(resp.text, "html.parser")
        rows = soup.select(self.cfg["selectors"]["ticket_row"])

        if not rows:
            log.info("Nenhuma linha de ticket encontrada (fila vazia?).")
            return []

        tickets = []
        for row in rows:
            tds = row.find_all("td")
            if len(tds) < 4:
                continue

            # td[0] — id interno
            checkbox = tds[0].find("input", {"name": "tids[]"})
            tid = checkbox["value"] if checkbox else ""
            if not tid:
                continue

            # td[1] — número visível
            number_el = tds[1].find("a", class_="preview")
            number    = number_el.get_text(strip=True) if number_el else tid

            # td[2] — data
            date = tds[2].get_text(strip=True) if len(tds) > 2 else ""

            # td[3] — título
            title_el = tds[3].find("a")
            title = (title_el.get_text(strip=True) if title_el
                     else tds[3].get_text(strip=True)) or "(sem título)"

            # td[4] — utilizador
            user = tds[4].get_text(strip=True) if len(tds) > 4 else ""

            # td[5] — prioridade
            priority = tds[5].get_text(strip=True) if len(tds) > 5 else ""

            tickets.append(Ticket(id=tid, number=number, title=title,
                                  date=date, user=user, priority=priority))
        return tickets

    # ── Som ─────────────────────────────────────────────────────────────

    def play_sound(self):
        sound = self.cfg.get("alert_sound", "default")
        if not sound:
            return
        try:
            if sound == "default":
                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            elif os.path.isfile(sound):
                winsound.PlaySound(sound, winsound.SND_FILENAME | winsound.SND_ASYNC)
        except Exception as e:
            log.warning(f"Som falhou: {e}")

    # ── Notificação ─────────────────────────────────────────────────────

    def notify(self, ticket: Ticket, reopened: bool = False):
        ticket_url = f"{self.cfg['base_url']}/scp/tickets.php?id={ticket.id}"
        lines = [ticket.title]
        if ticket.user:     lines.append(f"De: {ticket.user}")
        if ticket.priority: lines.append(f"Prioridade: {ticket.priority}")
        if ticket.date:     lines.append(ticket.date)

        try:
            # win11toast — notificações nativas Windows 11 fiáveis
            # audio=None porque o som é gerido pelo winsound abaixo
            win11_notify(
                title=(f"🔁 Ticket reaberto #{ticket.number}" if reopened
                       else f"🎫 Novo Ticket #{ticket.number}"),
                body="\n".join(lines),
                on_click=ticket_url,   # ← abre o ticket no browser ao clicar
                app_id="Monitor de Tickets",   # nome no topo da notificação
                audio=None,
                duration="long",
            )
            tipo = "reaberto" if reopened else "novo"
            log.info(f"✅ ({tipo}) #{ticket.number} | {ticket.title} | {ticket.user}")
        except Exception as e:
            log.warning(f"Notificação falhou ({e}).")
            print(f"\n🎫 #{ticket.number}: {ticket.title} ({ticket.user})\n   {ticket_url}\n")

        self.play_sound()

    # ── Verificação única ────────────────────────────────────────────────

    def check_once(self):
        """Uma verificação. Lança FetchError se não conseguir obter tickets."""
        with self._lock:
            tickets = self.fetch_tickets()
            self.last_check = datetime.now()
            self.last_count = len(tickets)

            unseen = [t for t in tickets if t.id not in self.seen_ids]
            current = {t.id for t in tickets}

            # Já vistos, mas não estavam na lista da última verificação
            reopened = []
            if self.prev_present is not None:
                reopened = [t for t in tickets
                            if t.id in self.seen_ids and t.id not in self.prev_present]

            prios = self.cfg["notify_priorities"]
            def wanted(t): return not prios or t.priority in prios

            if self.first_run:
                # Primeira execução: não inunda o utilizador com notificações
                self.seen_ids.update(t.id for t in tickets)
                self._save_state()
                self.first_run = False
                log.info(f"Primeira execução: {len(tickets)} tickets marcados como vistos.")
            elif unseen or reopened:
                new_ok = [t for t in unseen if wanted(t)]
                reopened_ok = [t for t in reopened if wanted(t)]
                if new_ok:
                    log.info(f"🆕 {len(new_ok)} ticket(s) novo(s)!")
                if reopened_ok:
                    log.info(f"🔁 {len(reopened_ok)} ticket(s) reaberto(s)!")
                for t in new_ok:
                    self.notify(t)
                for t in reopened_ok:
                    self.notify(t, reopened=True)
                self.seen_ids.update(t.id for t in unseen)
            else:
                log.info(f"Sem tickets novos. (total: {len(tickets)})")

            # Lista vazia pode ser erro de leitura da página: nesse caso não
            # esquece quais estavam presentes (evita falsos "reabertos").
            if tickets and current != self.prev_present:
                self.prev_present = current
                self._save_state()
            elif unseen:
                self._save_state()

            t = self.last_check.strftime("%H:%M")
            self._set_status(
                f"🟢 A monitorizar  |  último check: {t}  |  {self.last_count} tickets"
            )

    # ── Loop principal (corre em thread separada) ────────────────────────

    def run_loop(self):
        consecutive_errors = 0
        while True:
            try:
                if self.paused:
                    self._set_status("⏸ Pausado", "paused")
                elif not self.logged_in:
                    # Sem login (arranque sem rede, password errada, ...):
                    # tenta de novo no próximo ciclo em vez de desistir.
                    self.login()
                    if self.logged_in:
                        self.check_once()
                else:
                    self.check_once()
                    consecutive_errors = 0

            except Exception as e:
                consecutive_errors += 1
                log.error(f"Erro no loop ({consecutive_errors}x): {e}")
                self._set_status("⚠️ Erro — a tentar reconectar...", "error")
                if consecutive_errors >= 3:
                    log.warning("Re-login por erros consecutivos...")
                    self.session.cookies.clear()
                    self.logged_in = False
                    consecutive_errors = 0

            time.sleep(self.cfg["interval_seconds"])


# ─────────────────────────────────────────────
#  ÍCONE DA TRAY — círculo com "T" branco; cor = estado
# ─────────────────────────────────────────────
ICON_COLORS = {
    "ok":     (0, 120, 212),    # azul Windows
    "error":  (209, 52, 56),    # vermelho
    "paused": (128, 128, 128),  # cinzento
}

def create_tray_icon(state: str = "ok") -> Image.Image:
    img  = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse([2, 2, 62, 62], fill=ICON_COLORS.get(state, ICON_COLORS["ok"]))
    draw.rectangle([16, 14, 48, 24], fill="white")     # barra horizontal T
    draw.rectangle([26, 14, 38, 52], fill="white")     # barra vertical T
    return img


# ─────────────────────────────────────────────
#  ARRANCAR COM O WINDOWS (HKCU\...\Run, não precisa de admin)
# ─────────────────────────────────────────────
RUN_KEY   = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "TicketMonitor"

def _startup_command() -> str:
    if getattr(sys, "frozen", False):          # .exe
        return f'"{sys.executable}"'
    # .py: usa pythonw.exe (sem janela de consola) do mesmo Python/venv
    exe = sys.executable
    pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.exists(pyw):
        exe = pyw
    return f'"{exe}" "{os.path.abspath(__file__)}"'

def is_startup_enabled() -> bool:
    """True se o arranque automático aponta para ESTA cópia do programa."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, RUN_VALUE)
        return value == _startup_command()
    except OSError:
        return False

def set_startup(enabled: bool):
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                        winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, _startup_command())
        else:
            try:
                winreg.DeleteValue(key, RUN_VALUE)
            except FileNotFoundError:
                pass


# ─────────────────────────────────────────────
#  MENU DA TRAY
# ─────────────────────────────────────────────
def build_menu(monitor: TicketMonitor, cfg: dict) -> Menu:

    def toggle_pause(icon, item):
        monitor.paused = not monitor.paused
        log.info("⏸ Pausado." if monitor.paused else "▶ Retomado.")
        monitor._set_status("⏸ Pausado" if monitor.paused else "▶ A retomar...",
                           "paused" if monitor.paused else "ok")

    def check_now(icon, item):
        if monitor.paused or not monitor.logged_in:
            return
        def run():
            try:
                monitor.check_once()
            except Exception as e:
                log.error(f"Verificar agora falhou: {e}")
                monitor._set_status("⚠️ Erro na verificação — ver ticket_monitor.log", "error")
        threading.Thread(target=run, daemon=True).start()

    def toggle_startup(icon, item):
        try:
            enable = not is_startup_enabled()
            set_startup(enable)
            log.info("Arranque com o Windows " + ("ativado." if enable else "desativado."))
        except OSError as e:
            log.error(f"Não foi possível alterar o arranque com o Windows: {e}")

    def open_browser(icon, item):
        webbrowser.open(cfg["tickets_url"])

    def quit_app(icon, item):
        log.info("A sair...")
        icon.stop()

    return Menu(
        MenuItem(lambda item: monitor.status_text, None, enabled=False),
        Menu.SEPARATOR,
        MenuItem(lambda item: "▶ Retomar" if monitor.paused else "⏸ Pausar", toggle_pause),
        MenuItem("🔄 Verificar agora",  check_now),
        MenuItem("🌐 Abrir no browser", open_browser),
        Menu.SEPARATOR,
        MenuItem("Arrancar com o Windows", toggle_startup,
                 checked=lambda item: is_startup_enabled()),
        Menu.SEPARATOR,
        MenuItem("❌ Sair", quit_app),
    )


# ─────────────────────────────────────────────
#  ENTRY POINT
# ─────────────────────────────────────────────
if __name__ == "__main__":
    try:
        cfg = load_config()
    except (FileNotFoundError, ValueError) as e:
        # Se correr como .exe sem config.json, mostra popup de erro
        import ctypes
        ctypes.windll.user32.MessageBoxW(
            0, str(e),
            "Monitor de Tickets — Configuração em falta",
            0x10  # MB_ICONERROR
        )
        sys.exit(1)

    monitor = TicketMonitor(cfg)

    # Cria o ícone antes de arrancar o loop para poder passar a referência
    tray_icon = Icon(
        name="TicketMonitor",
        icon=create_tray_icon(),
        title="Monitor de Tickets",
        menu=build_menu(monitor, cfg),
    )

    # Passa a referência do ícone ao monitor para forçar atualizações do menu
    monitor.tray_icon = tray_icon

    # Monitor corre em background (daemon — termina automaticamente com a app)
    threading.Thread(target=monitor.run_loop, daemon=True).start()

    # Tray tem de correr na main thread no Windows
    tray_icon.run()