# Security Policy / 安全策略

## Reporting a vulnerability

Please do not open a public issue, pull request, or discussion for a
security vulnerability, and do not disclose it publicly before we have
had a chance to address it.

Email your report to contact@vertciti.com with a subject line beginning
"Security:". A useful report includes:

- the affected version or commit, and the component or file involved;
- what an attacker can do with the flaw, and who is affected;
- steps to reproduce it, or a proof of concept;
- any conditions the flaw depends on, such as configuration or account role;
- a suggested fix, if you have one; and
- how you would like to be credited, or whether you prefer not to be named.

Please leave out passwords, tokens, and personal data that the report does
not need, and redact any that appear in logs or screenshots.

We acknowledge reports within 3 business days. That acknowledgement
confirms we have received and logged the report; how long a fix takes
depends on the issue, and we will keep you posted as we work on it. If you
have not heard back within that window, please resend the report to the
same address.

## 报告漏洞

请勿以公开 issue、pull request 或 discussion 披露安全漏洞，也请勿在我们
处理之前公开细节。请写信至 contact@vertciti.com，标题以 "Security:" 开头，
并尽量附上受影响的版本或 commit、影响范围、复现步骤或概念验证、触发条件
与修复建议；日志与截图中的口令、令牌与个人数据请先脱敏。我们在 3 个工作日
内确认收到并登记；修复时长视问题而定，进展会同步告知。逾期未收到确认，
请向同一地址重发。

## 供应链钉版与 SBOM (SEC-A5)
- GitHub Actions 全部以 commit SHA 引用 (禁浮动 tag)，由 tests/test_supply_chain_pins.py 守门。
- Python 生产依赖在 requirements.txt 逐行 == 精确钉版，完整传递闭包锁定于 requirements.lock.txt (可复现安装: pip install -r requirements.lock.txt)；开发/CI 依赖在 requirements-dev.txt 同口径钉版。
- SBOM: tools/generate_sbom.py 自 requirements.lock.txt 生成 CycloneDX 1.5 清单；仓库根 sbom.cdx.json 为存档实例，CI 的 SBOM 工作流每次运行另产 artifact 存档 (保留 90 天)。
