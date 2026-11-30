# 观市

沪深主板行情研究与模拟交易终端。支持日、周、月 K 线、历史分时、自定义模拟本金和决策复盘。

## Windows 使用

在 [GitHub Releases](https://github.com/PlusF666/guanshi/releases/latest) 下载 `guanshi-windows-x64.exe`，双击运行。已有账户可先退出旧终端，再将新版放到原账户数据库所在目录。

## 策略验证

- 主模拟账户按收盘市场广度调整下一交易日的开仓上限。
- 打开「每日复盘 → 逐日策略验证」，查看用历史分钟数据检验的费后收益、最大回撤和次日涨跌。
- 打开「每日复盘 → 执行证据」，查看信号发现时的盘口、模拟账户决定、次日可卖报价及同行对照。
- 历史回放和盘口配对是模拟研究。行业覆盖、可成交盘口和样本数量会影响结果。

## 从源码运行

需要 Python 3.10 或更新版本。

```powershell
python -m pip install -r requirements.txt
python terminal.py
```

行情通过网络读取。模拟账户、成交、复盘和行情缓存保存在程序目录。
