# 飞牛 NAS（fnOS）部署指南

## 1. 全量迁移清洗书库（首次运行）

当原始电子书目录可访问时（例如在飞牛 NAS 或挂载了电子书硬盘的 Linux 环境），运行：

```bash
python3 scripts/migrate_from_ebookdb.py \
  --source-db /path/to/ebookdatabase.db \
  --output-dir /vol1/1000/ebooks_calibre \
  --path-remap /mnt/f=/vol1/1000/raw_ebooks \
  --link-mode copy
```

- 迁移完成后，`/vol1/1000/ebooks_calibre` 下会生成标准的 Calibre `metadata.db`、全部 23,048 本上架书籍、自动提取的封面以及 `book_sets_seed.json`（664 套套书）。
- 首次启动 `molly-main` 并配置书库路径为 `/books` 后，系统会自动将 `book_sets_seed.json` 导入套书表。

## 2. 飞牛 NAS Docker Compose 一键启动

1. 将整个 `Calibre_Web_Molly` 目录上传到飞牛 NAS（如 `/vol1/1000/docker/Calibre_Web_Molly`）。
2. 编辑 `docker/docker-compose.yml`，将两个 `volumes` 路径修改为你的实际飞牛存储卷路径。
3. 在飞牛「Docker → Compose」中新建项目，指向 `docker/docker-compose.yml` 并启动。

## 3. 访问与日常使用

- **主馆 / 管理端**：`http://<飞牛IP>:8083`
  - 默认管理员账号：`admin` / `admin123`（首次登录后请立即修改密码，并将书库位置设为 `/books`）。
  - 首页默认将套书折叠为单张套书封面卡片，顶部可一键切换“折叠 / 展开分册”。
  - 左侧进入 **「套书合集」** 可浏览、新建、编辑、排序、解散套书。
  - 左侧进入 **「人工分级工作台」** 可按分类、套书、关键词批量将书籍设为 `儿童` / `全年龄` / `成人`。
  - 上传外部新书时自动解析标准 Meta，默认分级为 `未分级`（不会泄露到儿童端口）。
- **儿童专属馆**：`http://<飞牛IP>:8084`
  - 后端 SQL 层强制过滤，**仅展示 `儿童` 与 `全年龄` 书籍及对应套书分册**。
  - 自动隐藏所有编辑、上传、删除、后台管理入口，且书库以 `:ro` 只读方式挂载，安全防误操作。
