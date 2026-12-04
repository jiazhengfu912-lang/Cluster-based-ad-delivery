# V22 双轴 UART 台架协议

协议版本 `VER=2`。以 32 KB HAL 双轴试转工程为基线，适用于电机脱开门板的台架。上电或复位保持 STEP 低电平，收到有效运动命令后才发脉冲。原点、限位、实际门板位置和展开到位仍待实物接入。整机顺序由 LPA3588J 负责。

## 接线和串口

| LPA3588J 的 3.3 V TTL UART1 | STM32 |
| --- | --- |
| `TX1` | `PA10 / USART1_RX` |
| `RX1` | `PA9 / USART1_TX` |
| 信号 `GND` | `GND` |

双方使用 `115200 / 8N1`，无流控。Linux 实机核对 UART1 节点（候选 `/dev/ttyS6`）、权限和占用。推杆使用的 RS485 为另一条链路。

## 报文

`AA 55 | VER:u8 | TYPE:u8 | OP:u8 | AXIS:u8 | SID:u32 | SEQ:u32 | LEN:u8 | DATA | CRC:u16`

- 多字节值低字节先传。`VER=2`，`TYPE=1` 请求、`2` 应答，`LEN` 为 DATA 长度，最大 24。CRC 覆盖 VER 至 DATA 末尾，CRC-16/CCITT-FALSE（多项式 `0x1021`、初值 `0xFFFF`、无反射、无输出异或，`123456789` 校验值 `0x29B1`）。
- 应答回显请求的 OP、AXIS、SID 和 SEQ。CRC 错误、版本不符、类型不符、长度超过 24 或半帧接收超过 20 ms 时丢弃帧。合法帧的参数错误回复 `REJECTED`。

| OP | 命令 | AXIS 与 DATA | 应答与行为 |
| --- | --- | --- | --- |
| `0x01` | `GET_STATUS` | AXIS=0，DATA 为 1 字节，`0` 查询、`1` 绑定 | `STATUS` 返回当前状态。绑定要求轴静止，非零 SID、SEQ=1 |
| `0x02` | `HOME` | AXIS=0，空 DATA | `REJECTED / PRECONDITION`，保留原点未确认状态 |
| `0x03` | `OPEN` | AXIS=1 轴一、2 轴二、3 两轴，DATA=`pulses:u16, dir_mask:u8`，支持调速时可追加 `speed_hz:u16` | 每个选中轴发 1～25000 脉冲，旧固件单次上限为 1600。目标频率默认 200 Hz，可选 200～1000 Hz。先回 `ACK`，发完回 `DONE`，中途停止回 `ABORTED`。bit0 对应 PB0，bit1 对应 PB1，置 1 为高电平，其余位为 0。台架动作是相对位移 |
| `0x04` | `E_STOP` | AXIS=0，空 DATA | 任意状态和 SID 下立即停发两路 STEP、锁存停止。如有活动 OPEN，先回该命令的 `ABORTED`，再回本命令 `DONE` |
| `0x05` | `CLEAR_FAULT` | AXIS=0，空 DATA | 有效会话且轴静止时清锁存，回 `DONE`。重新查询后才能接受新的 OPEN |

应答 DATA 固定 19 字节。字段顺序为 `phase:u8 | code:u8 | state:u8 | flags:u16 | fault:u8 | active_seq:u32 | last_motion_seq:u32 | last_motion_phase:u8 | cmd_pos:i32`。无活动或历史时对应序号和结果填 0。位置字段固定为 0。序号按当前会话解释。

| 字段 | 枚举和位定义 |
| --- | --- |
| phase | 0 STATUS，1 ACK，2 DONE，3 REJECTED，4 ABORTED |
| state | 2 READY，4 MOVING，5 INHIBITED |
| flags | bit15=1 表示台架模式，bit14=1 表示支持 5 字节 `OPEN`，bit13=1 表示单次 `OPEN` 支持 25000 脉冲/轴，bit5 是软件急停锁存，其余位为 0 |
| code、fault | 0 OK，1 BAD_REQUEST，2 UNSUPPORTED_AXIS，3 NO_SESSION，4 STALE_SEQ，5 BUSY，6 PRECONDITION，7 SW_ESTOP，12 LINK_LOSS，14 TIMER_ERROR，15 UART_ERROR |

## 会话与验收

1. 打开串口后先发 `GET_STATUS(0)`、SID=0，确认 `VER=2` 及台架标志。绑定时用新生成的非零 SID、SEQ=1。相同 SID 的重复绑定返回当前状态，保留序号、最近结果和心跳状态。不同 SID 绑定在运行时返回 BUSY，静止时则切换并清空请求历史，保留故障锁存。
2. 当前 SID 的普通请求 SEQ 严格递增，SEQ=0 保留。用当前 SID 每 **100 ms** 发新的 `GET_STATUS(0)`。无会话的查询和重复序号不刷新心跳。OPEN 只在空闲且未锁存、已收到 500 ms 内的有效轮询时接受。500 ms 无新轮询时中止进行中的运动并锁存 `LINK_LOSS`。异常和重连时通过查询最近结果核对，运动命令超时后直接进入状态确认流程。
3. 上位机先检查状态标志 bit14，支持时才发送带速度的 `OPEN`。3 字节命令的目标频率仍为 200 Hz。bit13 置位时可用一条 `OPEN` 发送完整行程，未置位时单次上限为 1600。固件从 100 Hz 起步，初始加减速参数为 800 脉冲/秒²，长行程用梯形速度曲线，短行程用三角速度曲线。两轴使用同一速度曲线，STEP 高电平为 100 µs。等待 `DONE` 时继续发心跳，上位机的完成超时为 `1.1 × 脉冲数 ÷ 目标频率 + 2 秒`。
4. 先断驱动器动力，通过串口确认上电静止、状态正常、错帧/重发无脉冲、软件急停及失联锁存。实际接电机试转时先确认门板传动脱开，先逐轴用短脉冲数点动，再试双轴。软件停止表示 STEP 已停发，驱动器可能继续提供保持力。

上电静止时，`GET_STATUS(0)`、SID=0、SEQ=1 的请求为 `AA 55 02 01 01 00 00 00 00 00 01 00 00 00 01 00 2F 6F`。当前固件在无故障或动作历史时的应答为 `AA 55 02 02 01 00 00 00 00 00 01 00 00 00 13 00 00 02 00 E0 00 00 00 00 00 00 00 00 00 00 00 00 00 00 E2 86`。旧调速固件的标志字高字节为 `C0`，末尾 CRC 为 `F6 1B`。初版的标志字高字节为 `80`，末尾 CRC 为 `FF 31`。
