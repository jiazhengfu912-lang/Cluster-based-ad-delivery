# V22 双轴步进电机 HAL 台架 · 32 KB 目标

J-Link 通过 SWD 读到低密度设备 ID `0x412`、Flash 容量 32 KB，且可读取 10 KB SRAM 的末地址。这个工程以 STM32F103C6 配置生成，链接范围为 32 KB Flash 和 10 KB SRAM。芯片顶面丝印可用于进一步核实完整料号。 [STM32F103x4/x6 数据手册](https://www.st.com/resource/en/datasheet/stm32f103c6.pdf)

## UART 联调版

烧录 [V22_UART_Bench_32K.hex](V22_UART_Bench_32K.hex) 后，上电或复位保持两轴静止。LPA3588J 通过 `USART1` 指定单轴或两轴用一条 `OPEN` 发送 1～25000 个脉冲，目标 STEP 频率可设为 200～1000 Hz，默认 200 Hz。TIM2 和 TIM3 在整次动作中持续计数，在周期边界切换脉冲间隔，按步数执行梯形或三角速度曲线。上位机可查询状态、发送软件急停和清故障，运动中失联会停发并锁存。接线和报文见 [UART 台架协议](UART_BENCH.md)。原点和限位接口待接入，试转时先脱开门板传动。

用 CubeMX 打开 [V22_Stepper_HAL_32K.ioc](V22_Stepper_HAL_32K.ioc) 查看配置。用 CubeIDE 的 **File → Import → Existing Projects into Workspace** 导入本目录，现场烧录使用 `Release` 构建的 HEX。应用入口在 [main.c](Core/Src/main.c)，串口协议和脉冲控制分别在 [uart_bench.c](Core/Src/uart_bench.c) 与 [stepper.c](Core/Src/stepper.c)。Release 启用链接时优化（LTO），镜像为 7344 字节，位于原程序的 9 页范围内。

J-Link 的 `SWDIO`、`SWCLK`、`GND` 和 `VTref` 分别接目标板 `PA13`、`PA14`、`GND` 和 `3V3`，目标板单独供电。

## 一块 ULN2003 接两台 2-DM556H

| 信号 | STM32 接 ULN 输入 | 对应 ULN 输出接驱动器 |
| --- | --- | --- |
| 轴 1 STEP | `PA0 / TIM2_CH1 → IN1` | 驱动器 1 `PUL−` |
| 轴 1 DIR | `PB0 → IN2` | 驱动器 1 `DIR−` |
| 轴 2 STEP | `PA6 / TIM3_CH1 → IN3` | 驱动器 2 `PUL−` |
| 轴 2 DIR | `PB1 → IN4` | 驱动器 2 `DIR−` |

原台架 ULN 板的 `IN1` 对应现场标为 `OUT4` 的插针。断开驱动器动力与待测输出线，保留共地，断开相应 STM32 信号线后再把 `IN2～IN4` 逐一路接 `GND` 和 `3V3`，确认各自会被拉低的输出插针。测完恢复四根 STM32 信号线。

两台驱动器的 `PUL+` 和 `DIR+` 共接稳压 `+5 V`。STM32、ULN 和 5 V 信号电源负端共地，各驱动器动力端接 24 V。`ENA+ / ENA−` 台架试转时留空。每台电机的两组绕组接各自驱动器的 `A+ / A−`、`B+ / B−`。两台驱动器的 `SW5–SW8` 均设为 `OFF、OFF、ON、ON`，电流档按电机额定相电流配置。

## 验证

当前连续脉冲版已通过 Release 构建、J-Link 烧录与回读校验。复位后确认 MCU 正常运行，两路 STEP 保持低电平。主机模型覆盖 1000 Hz 匀速时的 1 ms 周期、双轴各 25000 脉冲、最后一脉冲结束后保持低电平、急停和失联停机。配套上位机已部署并收到新版固件状态应答，实际带载运行和 STEP 波形待实测。

上一版加减速固件已通过 J-Link 写入和完整回读校验，并确认复位后两路 STEP 保持低电平。

上一版 UART 定频调速固件经 J-Link 烧录，固件回读一致，应用区之外的页与烧录前备份一致。启动时两路 STEP 均为低电平、两个定时器均停止。

单轴基线 `5c421d5` 已经由 J-Link 烧录和回读校验，并实测复位后电机轴一圈自动停止。双轴版已通过 CubeIDE 构建和固件寄存器模型测试，两次复位均验证两路各发 1600 个脉冲后停止，任一定时器超时两路均停止。

双轴版经 J-Link 烧录，32 KB Flash 完整回读校验通过。操作者用肉眼面对各电机露出的转轴观察，两台电机在各自的观察视角下均逆时针转了一圈。左右门板各自的展开方向和限位位置待实物标定。

以上双轴实物结果对应 [原双轴自动试转 HEX](V22_Stepper_HAL_32K.hex)。该镜像上电和复位会自动转一圈。串口联调使用上面的 UART 台架镜像。
