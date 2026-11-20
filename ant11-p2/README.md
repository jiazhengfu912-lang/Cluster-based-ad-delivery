# 单台 ANT-11-P2 台架验证

程序运行在 Linux，使用 Python 3.8 或更高版本的标准库。串口参数为 Modbus RTU、9600 / 8N1，站号固定为默认的 `0x05`。LPA3588 文档的 RS485 节点是 `/dev/ttyS0`，接线后用实机核对。控制盒使用 `Ⅰ-485-A/B` 用户通信口。

## 文件放置

Linux 工程目录用 `/home/neardi/cluster-v22/ant11-p2/`。源码、说明和台架记录放在同一目录下。程序只访问所选串口，结果输出到终端。

```text
/home/neardi/cluster-v22/ant11-p2/
├── p2_bench.py
├── README.md
├── tests/
└── logs/          # 需要保存记录时创建
```

本项目可直接在 LPA3588 上维护。在 VS Code 用 Remote-SSH 打开 /home/neardi/cluster-v22/ant11-p2/，修改和测试都在该目录完成。

## 台架步骤

接线完成后，确认总线上只有一台 P2，串口无其他程序占用。先检查 `ls -l /dev/ttyS0` 和当前账户的串口权限。

```bash
cd ~/cluster-v22/ant11-p2
python3 p2_bench.py status
```

这一步只发送 `05 04 00 00 00 05 31 8D`，显示位置、运动状态、告警和上下到位信号。先取得稳定反馈，再进入动作验证。

手动动作前，由现场人员确认机构可回缩，零位之后有至少 50 mm 的可用行程，并可现场断能停机。下面的命令会让推杆动作。

```bash
python3 p2_bench.py cycle
```

- 读取初始状态和控制盒上下限位。
- 请求回零，等待停止、下到位、无告警，并且连续两次读到相同位置。
- 将实际零位加 50 mm。实际零位若为 2 mm，目标为 52 mm。确认目标在设定限位内，再写入目标位置 4 并触发运行。
- 用停止状态及连续读数确认到位，位置容差为 1 mm。实物位移用尺复核。
- 动作阶段出错、中断或超时，程序尝试发送停止命令。写入应答只说明收到命令，现场人员负责确认实际停机。

程序每次手动调用执行一次，当前用于台架验证。保留记录时可将输出写到项目里的 `logs/`。

```bash
mkdir -p logs
set -o pipefail
python3 -u p2_bench.py status 2>&1 | tee "logs/status-$(date +%Y%m%d-%H%M%S).log"
```

## 软件验证

在 Linux 开发环境里运行 `python3 -B -m unittest discover -s tests -v`。测试使用 Linux 伪串口，与实机 RS485、回零和实物位移分开验收。

寄存器依据项目资料目录中的《升顶机构通讯参数及控制功能要求 V2-20241203.xls》和《升顶结构 MODBUS 协议一览-20240909.pdf》。串口节点见 [临滴 LPA3588 接口定义](https://wiki.neardi.net/zh-Hans/docs/rockchip-rk3588/lpa3588/gettings-started/interface/#rs485-%E4%BD%BF%E7%94%A8)。
