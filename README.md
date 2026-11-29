# Cluster-based ad delivery

集群小车 V22 的开发仓库，包含 LPA3588J 的 ANT-11-P2 台架程序和 STM32 步进电机下位机工程。

## 项目进度

| 日期 | 进度 |
| --- | --- |
| 2026-11-19 | 完成单台 P2 的 Python 台架程序。默认运行只读状态查询，`cycle` 提供一次回零并伸出 50 mm 的验证流程。控制盒保留协议默认从站地址 `0x05`。 |
| 2026-11-19 | LPA3588 的串口打开后，尝试查询状态时等待 Modbus 应答超时。当时控制盒供电和接线尚未就绪，实物通信与行程待验证。 |
| 2026-11-20 | 在 LPA3588 上重新运行软件单元测试和命令行帮助检查，均通过。 |
| 2026-11-24 | STM32 单轴 HAL 固件通过 J-Link 烧录和回读校验。台架实测确认，按下复位键后电机轴恰好转一圈并自动停止。 |

## 目录

- [`ant11-p2/p2_bench.py`](ant11-p2/p2_bench.py) · 单台 P2 台架程序
- [`ant11-p2/tests/`](ant11-p2/tests/) · 本地软件测试
- [`ant11-p2/README.md`](ant11-p2/README.md) · 串口、运行方法和验证步骤
- [`stm32-v22-stepper/`](stm32-v22-stepper/README.md) · 32 KB STM32 双轴 UART 台架固件、CubeMX 配置、烧录文件和接线说明

在 Linux 上查看帮助和运行单元测试：

```bash
cd ant11-p2
python3 p2_bench.py --help
python3 -B -m unittest discover -s tests -v
```

## 下一步

先确认一台 P2 已供电，RS485 已接到用户通信口。收到有效的只读状态应答后，再做一次回零和伸出 50 mm 的台架试验，并记录实测行程。四台控制盒的总线集成和整机联调留待后续阶段。
