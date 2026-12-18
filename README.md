# 🎫 Ticket Monitor — osTicket

Monitor automático de novos tickets para osTicket com notificações nativas no Windows.

## Funcionalidades

- Ícone discreto na barra de tarefas (junto ao relógio) — azul = OK, vermelho = erro, cinzento = pausa
- Opção para arrancar automaticamente com o Windows
- Avisa também quando um ticket antigo é reaberto
- Notificação nativa Windows 10/11 ao receber ticket novo
- Som de alerta do Windows
- Abre o ticket no browser ao clicar na notificação
- Verifica novos tickets a cada 2 minutos (configurável)
- Re-login automático se a sessão expirar ou se arrancar sem rede
- Na primeira execução não notifica os tickets que já existem
- Log em `ticket_monitor.log`
- Credenciais seguras em ficheiro local (nunca no repositório)

## Menu da tray (clique direito no ícone)

```
🟢 A monitorizar  |  último check: 14:32  |  8 tickets
─────────────────────────────────────────────────────
⏸ Pausar
🔄 Verificar agora
🌐 Abrir no browser
─────────────────────────────────────────────────────
✓ Arrancar com o Windows
─────────────────────────────────────────────────────
❌ Sair
```

## Instalação

### Requisitos
- Python 3.10+
- Windows 10 ou 11

### Passos

**1. Clona o repositório**
```bash
git clone https://github.com/joaosxntos/ticket-monitor.git
cd ticket-monitor
```

**2. Instala as dependências**
```bash
pip install -r requirements.txt
```

**3. Cria o ficheiro `config.json`** na pasta do projeto com as tuas credenciais:
```json
{
    "base_url": "https://empresa.supportsystem.com",
    "username": "o_teu_utilizador",
    "password": "a_tua_password"
}
```

Opcionalmente, podes acrescentar estas definições (os valores abaixo são os de defeito):
```json
    "interval_seconds": 120,
    "notify_priorities": [],
    "alert_sound": "default"
```
- `notify_priorities` — lista de prioridades a notificar (ex: `["Alta", "Urgente"]`); vazia = todas
- `alert_sound` — `"default"` (som do Windows), caminho para um `.wav`, ou `null` (sem som)

> ⚠️ O `config.json` está no `.gitignore` — as tuas credenciais nunca são enviadas para o GitHub.

**4. Corre**
```bash
python ticket_monitor.py
```

O ícone 🔵 aparece na barra de tarefas junto ao relógio.

## Gerar o executável (.exe)

Para distribuir aos colegas sem precisarem de instalar Python:

```bash
build.bat
```

Gera `dist\TicketMonitor.exe`. Partilha esse ficheiro juntamente com um `config.json` em branco para cada colega preencher com as suas credenciais.

## Estrutura do projeto

```
📁 ticket-monitor
 ├── ticket_monitor.py   ← código principal
 ├── build.bat           ← gera o .exe
 ├── requirements.txt    ← dependências Python
 ├── README.md
 ├── .gitignore
 ├── config.json         ← credenciais (não está no repositório)
 ├── seen_tickets.json   ← criado automaticamente ao correr
 └── ticket_monitor.log  ← log, criado automaticamente
```

## Tecnologias

- [requests](https://requests.readthedocs.io) + [BeautifulSoup4](https://www.crummy.com/software/BeautifulSoup/) — scraping
- [win11toast](https://github.com/GitHub30/win11toast) — notificações Windows nativas
- [pystray](https://github.com/moses-palmer/pystray) — ícone na system tray
- [Pillow](https://python-pillow.org) — geração do ícone
- [PyInstaller](https://pyinstaller.org) — compilação para .exe
