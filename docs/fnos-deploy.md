# 飞牛 NAS（fnOS）部署指南

本镜像已内置 **Calibre `ebook-convert`（`/usr/bin/ebook-convert`）**，部署后即可在单书编辑页直接使用格式转换（`EPUB / MOBI / AZW3 / PDF / TXT` 互转）。

---

## 第一步：全量迁移清洗书库（首次运行）

在挂载了原始电子书的电脑或飞牛 NAS SSH 中，运行迁移脚本生成标准 Calibre 书库：

```bash
python3 scripts/migrate_from_ebookdb.py \
  --source-db /path/to/ebookdatabase.db \
  --output-dir /vol1/1000/ebooks_calibre \
  --path-remap /mnt/f=/vol1/1000/raw_ebooks \
  --link-mode copy
```

迁移完成后，`/vol1/1000/ebooks_calibre` 会包含 `metadata.db`、全部 23,048 本上架书、自动提取的封面以及 `book_sets_seed.json`（664 套套书）。

---

## 第二步：部署到飞牛 NAS（三种方式任选其一）

不需要必须通过 GitHub，你可以根据习惯选择下面最方便的一种：

### 方式 A：直接拷贝源码到飞牛，用 Compose 本地构建（最直接、不依赖 GitHub）
1. 通过 SMB 或飞牛文件管理，把整个 `Calibre_Web_Molly` 文件夹上传到飞牛，例如：
   `/vol1/1000/docker/Calibre_Web_Molly`
2. 打开 `docker/docker-compose.yml`，把两个服务的 `volumes` 路径改成你飞牛上的实际路径。
3. 打开飞牛 **Docker → Compose → 新增项目**：
   - 路径选择 `/vol1/1000/docker/Calibre_Web_Molly/docker`
   - 使用已有的 `docker-compose.yml`
   - 点击 **构建并启动**（首次构建约需 3~5 分钟下载依赖与 calibre，之后启动秒开）。

### 方式 B：通过 GitHub 自动打包镜像（最适合以后经常改代码、一键更新）
1. 在 GitHub 新建一个仓库（例如 `Calibre_Web_Molly`），把本地项目推送上去：
   ```bash
   git remote add origin https://github.com/<你的用户名>/Calibre_Web_Molly.git
   git push -u origin master
   ```
2. 仓库已内置 `.github/workflows/docker-publish.yml`，每次 `git push` 会自动在 GitHub Actions 里打好镜像并发布到：
   `ghcr.io/<你的用户名>/calibre-web-molly:latest`
3. 在飞牛 Docker → Compose 中把 `build:` 换成 `image: ghcr.io/<你的用户名>/calibre-web-molly:latest`，以后只要在飞牛点「重新拉取镜像并更新」即可升级。

### 方式 C：本地电脑打包成 `.tar` 传给飞牛（适合飞牛网络拉取慢的情况）
1. 在本机 WSL 里构建并导出镜像：
   ```bash
   cd /home/richard/project/Calibre_Web_Molly
   docker build -f docker/Dockerfile -t calibre-web-molly:latest .
   docker save -o calibre-web-molly.tar calibre-web-molly:latest
   ```
2. 把 `calibre-web-molly.tar` 上传到飞牛，在飞牛 **Docker → 镜像 → 导入本地镜像**。
3. 在 `docker-compose.yml` 中把 `build:` 注释掉，改为 `image: calibre-web-molly:latest` 启动即可。

---

## 第三步：首次初始化与访问

- **主馆 / 管理端**：`http://<飞牛IP>:8083`
  - 默认账号：`admin` / `admin123`（首次登录后请修改密码）。
  - 书库目录填写：`/books`。
  - 格式转换器路径（管理 → 基本配置 → 外部程序路径）：填写 `/usr/bin/ebook-convert`。
  - 首次打开后会自动将 `/books/book_sets_seed.json` 导入套书表。
- **儿童专属馆**：`http://<飞牛IP>:8084`
  - 无需登录即可浏览与在线阅读，SQL 层强隔离仅展示 `儿童` 与 `全年龄` 书籍，且以 `:ro` 只读挂载书库。
