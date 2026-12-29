这四张头像复用用户指定的 Multica 工作区中已有 smudge BOT 的原始 PNG。

| 文件 | 角色 | 形象 |
| --- | --- | --- |
| dev.png | Devbot | 战斗猫 |
| review.png | Reviewbot | 防御猫 |
| verify.png | Verifybot | 野兽猫 |
| qa.png | QAbot | 侦察猫 |

其余十张使用内置 `imagegen` 生成，保持统一的立体玩偶风格；原始生成提示词与文件 SHA-256 摘要保存在 [prompts.json](prompts.json)。

| 文件 | 角色 | 动物 |
| --- | --- | --- |
| dispatch.png | Dispatchbot | 边牧 |
| issue.png | Issuebot | 鹈鹕 |
| feature.png | Featurebot（兼容 Scanbot） | 海狸 |
| explore.png | Explorebot | 狐狸 |
| testcase.png | Testcasebot（兼容 Testbot） | 浣熊 |
| general.png | Generalbot | 海豚 |
| patrol.png | 项目巡检 | 猫头鹰 |
| watchdog.png | Watchdog | 杜宾犬 |
| rsi.png | RSI | 章鱼 |
| rsi-fix.png | RSI 修复 | 啄木鸟 |

安装时通过当前 CLI profile 上传至目标工作区，不保存来源工作区地址或头像访问链接。PNG 随不可变 runtime release 分发并参与内容校验。

四个执行角色还提供 `dev-<palette>.png`、`review-<palette>.png`、`verify-<palette>.png`、`qa-<palette>.png`，共 12 套、48 张用户色环和底色版本。原图不改色。文件摘要、色值和原图摘要见 [user-palettes.json](user-palettes.json)。这些版本经用户选择以程序离线生成；安装仅选用文件，不运行图像处理或生图服务。
