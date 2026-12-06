# Calibre_Web_Molly

基于 **Calibre-Web** 二次开发的私有家庭电子书图书馆，专为 **飞牛 NAS（fnOS）** 与大规模清洗书库（`ebookdb`）定制。

## 核心特性（规划中）
- **套书支持**：仅将 `book_sets` 作为套书，主书架默认折叠为单张套书封面卡片，点开查看有序分册，支持独立增删改套书。
- **自定义 Meta 保留 + 新书兼容**：利用 Calibre 原生 Custom Columns 保留 `副标题`、`作者国籍/朝代`、`版本`、`明细`、`卷册`、`原始分类`、`阅读分级`，同时 100% 兼容外部下载的标准电子书自动解析。
- **网页在线阅读**：内置 EPUB / PDF 在线阅读器，支持 `mobi/azw3` 转换。
- **成人/儿童分级双端口**：飞牛 NAS Docker Compose 双端口部署（如 `8083` 主馆 + `8084` 儿童专属馆），儿童端 SQL 层强制隔离且隐藏编辑管理入口。

详细设计见 [PLAN.md](./PLAN.md)。

## 目录结构
- `calibre-web/`：Calibre-Web 二开源码
- `scripts/`：从 `ebookdatabase.db` 迁移建库与校验脚本
- `docker/`：飞牛 NAS Docker 镜像与双端口编排配置
- `docs/`：部署与运维说明
- `data_sample/`：本地开发测试样本库（不入库）
