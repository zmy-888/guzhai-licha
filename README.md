# 股债利差 · 实时观测（公网版）

**访问地址：<https://zmy-888.github.io/guzhai-licha/>**

微信扫码打开（可直接发给朋友）：

![微信扫码](docs/wechat_qr.png)

面向微信内打开的轻量 H5。包含 **沪深300、上证50、中证500、上证100** 四个指数：

- 股债利差 = 1/PE(TTM) − 10年期国债收益率
- 盘中估算：用最新官方 PE × 实时指数点位 / 最新官方收盘点位
- 2.5 年滚动均值 ± 2σ 布林通道、近 10 年历史分位
- **股债相关性**：股票日收益与 10 年期国债日收益（收益率变动反向）的 20 / 60 / 120 日滚动 Pearson 相关系数
- 轻量 Canvas 图表、触屏查看某日明细、分享/复制链接

## 数据怎么更新

- 官方日线：GitHub Actions 在工作日北京时间 08:00–20:40 每 20 分钟运行一次，抓取乐咕乐股/中证指数/东方财富数据，更新 `data/cache.json` 与 `site/data/*.json`，随后自动部署 GitHub Pages。
- 盘中估算：页面在浏览器里直接读取腾讯行情（`qt.gtimg.cn`），交易时段每 20 秒更新；不依赖服务器。
- 10 年期国债收益率：官方日线数据的一部分，随 Actions 更新。

## 目录

```text
data/cache.json         官方数据缓存（供 Actions 增量抓取）
scripts/export_public_data.py  导出 site/data/*.json
site/index.html         手机版页面（也会被本地桌面程序使用）
site/calc.js            滚动均线、分位、信号与股债相关性计算
site/data/*.json        每个指数一份的静态数据
.github/workflows/pages.yml    定时更新 + Pages 部署
```

## 本地运行静态预览

```powershell
python scripts/export_public_data.py
python -m http.server 8766 --directory site
# 打开 http://127.0.0.1:8766/?static=1
```

本地桌面程序仍保留在单独的「股债利差」文件夹中；这里只放公网版本需要的文件。

## 说明

- 上证50、中证500：中证指数官方日线 PE，经乐咕乐股月度同口径 PE 校准。
- 上证100：中证指数官方日线 PE 直接计算（乐咕暂无该指数月度校准数据）。
- 股债相关性：`corr(股票日收益, 10Y收益率日变动的反向)`，滚动窗口 20/60/120 个交易日；负值表示股债反向（债券有分散作用），正值表示同向。
- 数据仅供研究参考，不构成投资建议。

![手机版股债相关性](docs/wechat_correlation.png)
