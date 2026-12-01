#!/bin/bash
# Installs the study bot as a background service that starts on boot. Run on the Raspberry Pi.
set -e
sudo tee /etc/systemd/system/studybot.service > /dev/null <<EOF
[Unit]
Description=Study bot
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$HOME/studybot
ExecStart=$HOME/studybot/.venv/bin/python bot.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now studybot
sleep 3
sudo systemctl status studybot --no-pager
