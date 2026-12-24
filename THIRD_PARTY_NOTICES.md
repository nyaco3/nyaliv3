# 第三方组件与素材

此文件为发布候选审查清单。下列第三方内容保留各自权利及许可，项目根许可证不能替代第三方授权。

## 随附 Web 组件

详见 [vendor 说明](server/static/vendor/README.md) 及[版本与校验清单](server/static/vendor/manifest.json)。

| 组件 | 版本 | 随附许可 |
|---|---|---|
| marked | 18.1.3 | [MIT](server/static/vendor/marked-LICENSE.txt) |
| DOMPurify | 3.4.17 | [MPL-2.0 OR Apache-2.0](server/static/vendor/dompurify-LICENSE.txt) |
| jsQR | 1.4.0 | [Apache-2.0](server/static/vendor/jsqr-LICENSE.txt) |
| KaTeX | 0.19.1 | [MIT](server/static/vendor/katex-LICENSE.txt)，本地 CSS 调整见 vendor 说明 |
| Prism 图片 | — | [MIT，Copyright (c) 2025 Mari2233](server/static/img/prism/LICENSE) |

## 项目原创素材

`server/static/img/` 下的 `btn/`、`deco/`、`star/` 由 nyaco3 使用画世界 Lite 绘制。`apple-touch-icon.png` 由 nyaco3 手写 SVG 后截图生成。以上原创图片采用 [AGPL-3.0-only](LICENSE)。`prism/` 的独立授权见上表。

项目维护者已确认 `prompt/roles.json` 中的出厂角色提示词可随项目公开。用户自建角色和本地角色覆盖不属于发行内容。

## 界面字体

公开源码和部署包不包含 `server/static/fonts/` 下的界面字体。用户可自行选择系统字体或在浏览器中导入自己有权使用的字体，字体文件不会上传。KaTeX 数学字体不受此排除规则影响。

## 公开前待确认

- 核实画世界 Lite 原始工程和手写图标 SVG 的留存情况及可编辑源文件的提供方式。
- 检查运行依赖及随附压缩组件对应源码的获取方式。Python 依赖由 requirements 清单安装，未在本仓库中捆绑其安装包。

待确认项不表示已获得公开分发许可。未确认前不要发布包含这些素材的仓库或部署包。
