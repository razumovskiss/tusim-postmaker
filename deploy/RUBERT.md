# Local RuBERT on Ubuntu

The optional worker uses [super-apple/spam-classifier-ru](https://huggingface.co/super-apple/spam-classifier-ru/tree/88a492efc41e76dcd2c67d7f63fa2f162b696c43).
It runs single unpadded sequences on CPU, up to 128 tokens including special
tokens. The worker verifies both files before loading weights. Its forward
pass implements only this particular BERT configuration. Keep filenames,
hashes, class order (spam = 1), dimensions and tokenization pinned together.

## Installation

The main unit and directories in deploy/README.md must already exist.
Run as root, once, on a fresh install with Python 3.12 and venv support.

```sh
set -eu
d=/opt/tusim/rubert-88a492e
test ! -e "$d"
install -d -m 0750 -o root -g tusimbot "$d"
cd "$d"
umask 022
base=https://huggingface.co/super-apple/spam-classifier-ru/resolve/88a492efc41e76dcd2c67d7f63fa2f162b696c43
for file in model.safetensors tokenizer.json
do
    curl --proto '=https' --proto-redir '=https' -fsSL "$base/$file" -o "$file"
done
python3 -m venv venv
venv/bin/python -m pip install --no-deps --only-binary=:all: numpy==2.2.6 scipy==1.15.3 tokenizers==0.21.4 safetensors==0.5.3
```

Install deploy/tusim-rubert.service as /etc/systemd/system/tusim-rubert.service
with root ownership and mode 0644. After switching current to a release
containing the worker, run `systemctl daemon-reload` and
`systemctl enable --now tusim-rubert.service`. Restart the worker when
changing its code. Verify it independently from the bot.

```sh
cd /opt/tusim/current
runuser -u tusimbot -- /opt/tusim/venv/bin/python -B - <<'PY'
import asyncio
from app.services.discussion_guard import local_score
assert asyncio.run(local_score("привет как дела")) < 0.1
assert asyncio.run(local_score("Удаленка, без опыта, выплаты на карту каждый день. Пишите в лс")) >= 0.99
PY
systemctl show tusim-rubert -p ActiveState -p MemoryCurrent -p NRestarts
```

## Decision and recovery

The worker receives only candidate texts over a Unix socket. It has no
external network, bot environment or access to the bot database. The bot
waits at most one second with up to eight outstanding requests. Stop the
extra classifier with `systemctl disable --now tusim-rubert.service`.
TG-Spam, explicit rules and owner feedback keep working independently.

An extra ban requires independent offer signals and a score of at least
0.995. During the first five observed text messages or captions per author,
or when another author repeats a normalized message within ten minutes,
the threshold is 0.99 and more combinations of signals qualify. Previous
authors are never sanctioned retroactively. A high score is not a calibrated
probability. Ticket sales, reports and owner ham have dedicated safeguards.
The owner commands train TG-Spam and apply overrides. RuBERT weights stay
fixed. Check /banstats for decisions, attempts and Telegram rejections.
