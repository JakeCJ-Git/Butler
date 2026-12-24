# 把管家搬到 Ubuntu 服务器

下面的命令在服务器上一行一行输入。`sudo` 会问你的密码。服务器上别的 Docker 程序不会被动到。

## 1. 安装

1. 装基本工具：`sudo apt install python3-venv zstd`
2. 把整个项目文件夹复制到服务器，进入那个文件夹。
3. 先看它打算做什么（不改任何东西）：`bash deploy/install.sh --dry-run`
4. 真的安装：`sudo bash deploy/install.sh`，看完说明后输入 `yes`。

装两次没关系：程序会更新，你的设置和数据保留。

## 2. 模型（Ollama）

管家用自己的 Ollama 服务（端口 11436），和服务器上别的东西分开。

1. 看有没有 `/usr/bin/ollama`。没有就装（官方页 https://docs.ollama.com/linux）：

       curl -fsSL https://ollama.com/download/ollama-linux-amd64.tar.zst | sudo tar x -C /usr
       curl -fsSL https://ollama.com/download/ollama-linux-amd64-rocm.tar.zst | sudo tar x -C /usr

   第二行是 AMD 显卡用的。如果 ollama 装在 `/usr/local/bin/ollama`，把 `/etc/systemd/system/butler-ollama.service` 里的路径改掉。
2. AMD 显卡：官方支持 ROCm（需要 ROCm v7 驱动）和 Vulkan（装好就默认开）。你的卡不在 ROCm 名单里就靠 Vulkan。见 https://docs.ollama.com/gpu
3. 把模型搬过来：旧电脑的 `C:\Users\<你>\.ollama\models` 文件夹整个复制到服务器的 `/var/lib/butler/ollama/models`，然后：

       sudo chown -R butler:butler /var/lib/butler/ollama
       sudo systemctl enable --now butler-ollama

4. **装好后要量的（我们没有这台机器，速度不保证）：**
   - `OLLAMA_HOST=127.0.0.1:11436 ollama ps`（先给管家发一句话）：`butler-text:4b` 是不是 `100% GPU`、`CONTEXT` 是不是 8192。4 GB 显卡装不下时会有一部分跑在 CPU，会很慢。
   - `journalctl -u butler-ollama`：用的是 ROCm、Vulkan 还是只有 CPU。
   - 发几句常用的话，记下每句要几秒。
   - 向量模型 `qwen3-embedding:0.6b` 应该在 CPU（`ollama ps` 里）。

## 3. 填设置

    sudo nano /etc/butler/butler.env

每一项上面有一行说明。至少要填 WAHA 密钥、`WHATSAPP_HOOK_HMAC_KEY`、`HA_URL`、`HA_TOKEN`（旧电脑的 `waha/.env` 里有）。

- `BUTLER_WEBHOOK_HOST`：用 `ip -4 addr show docker0` 看地址，一般是 `172.17.0.1`。防火墙开着的话，要允许 Docker 访问本机的 8765 端口。
- WAHA：把旧电脑的 `waha/.env` 放到 `/opt/butler/waha/.env`，然后 `cd /opt/butler/waha && sudo docker compose up -d`。它用本机 3000 端口，先确认没有别的程序占着。WhatsApp 要重新扫码。
- `BUTLER_HA_RESTART_CMD`：管家服务不允许用 `sudo` 提权，所以写一条普通用户 `butler` 能执行的命令；不确定就留空。
- 要听语音消息：`sudo /opt/butler/.venv/bin/pip install faster-whisper`，再把旧电脑 `C:\Users\<你>\.cache\huggingface` 复制到 `/var/lib/butler/.cache/huggingface`（改成 butler 所有）。
- 要收文件：装 ClamAV 并设 `BUTLER_FILE_SCAN=clamd`。

## 4. 从旧电脑搬数据

1. **先停掉旧电脑上的管家**（两个管家不能同时回消息）。
2. 旧电脑，在项目文件夹里：`python -m butler.backup make`。记下它说的备份文件位置（`data\backups\butler-日期-时间.tar.gz`）。
3. 把这个文件复制到服务器，例如 `/tmp/`，再让管家用户读得到：`sudo chown butler /tmp/butler-日期-时间.tar.gz`。
4. 服务器：

       cd /opt/butler
       sudo -u butler .venv/bin/python -m butler.backup restore /tmp/butler-日期-时间.tar.gz /var/lib/butler

   看到“检查通过”才算好。那个文件夹里已经有数据的话它会拒绝，不会覆盖。
5. 备份里**没有**密钥和登录文件。用到账单邮件的话，把旧电脑 `data` 里的 `gmail_client.json`、`gmail_token.json` 复制到 `/var/lib/butler/`，再 `sudo chown butler:butler /var/lib/butler/gmail_*.json`。
6. 删掉 `/tmp` 里的备份文件。
7. 启动：

       sudo systemctl enable --now butler butler-backup.timer

## 5. 检查有没有在跑

- `systemctl status butler butler-ollama`：要看到 `active (running)`。
- `journalctl -u butler -n 50`：最后的记录，应该有“Butler 已启动”。
- 在 WhatsApp 发一句话给管家。
- `systemctl list-timers butler-backup.timer`：下次备份时间（每天 03:30）。
- 马上做一次备份试试：`sudo systemctl start butler-backup` 然后 `journalctl -u butler-backup -n 20`。
- 备份和数据在同一个硬盘上。请常把 `/var/lib/butler/backups` 里最新的文件复制到别的机器。自动保留最近 7 天和 5 个星期。`BUTLER_BACKUP_DIR` 请留空：服务只允许写 `/var/lib/butler`。

## 6. 回到旧电脑

1. 服务器：`sudo systemctl disable --now butler butler-backup.timer`
2. 服务器做最后一份备份：`sudo systemctl start butler-backup`，把最新的文件复制回旧电脑（备份只有管家用户能读，先 `sudo cp` 出来再 `sudo chown <你的用户名>`）。
3. 旧电脑：把原来的 `data` 文件夹改名（例如 `data_old`），然后
   `python -m butler.backup restore <备份文件> data`
4. 从 `data_old` 把 `gmail_*.json` 复制回 `data`。
5. 旧电脑照原来的方法启动管家，WhatsApp 重新扫码。
