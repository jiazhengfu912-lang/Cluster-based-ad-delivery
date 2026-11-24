# V22 步进电机 HAL 工程 · 32 KB 目标

J-Link 通过 SWD 读到低密度设备 ID `0x412`、Flash 容量 32 KB，且可读取 10 KB SRAM 的末地址。这个工程以 STM32F103C6 配置生成，链接范围为 32 KB Flash 和 10 KB SRAM。芯片顶面丝印可用于进一步核实完整料号。 [STM32F103x4/x6 数据手册](https://www.st.com/resource/en/datasheet/stm32f103c6.pdf)

这个工程用于 V22 单轴台架。每次上电或复位等待约 1 秒，`PA0/TIM2_CH1` 以约 200 Hz 发出 1600 个脉冲，`PB0` 给出方向，随后 `PA0` 保持低电平。2-DM556H 设为 1600 脉冲/圈时，指令对应 AFDE `57HD9207Y-15B` 电机轴一圈。第二轴和 RK3588 串口控制待集成。

用 CubeMX 打开 [V22_Stepper_HAL_32K.ioc](V22_Stepper_HAL_32K.ioc) 查看配置。用 CubeIDE 的 **File → Import → Existing Projects into Workspace** 导入本目录并构建 `Debug`。应用入口在 [main.c](Core/Src/main.c)，脉冲控制在 [stepper.c](Core/Src/stepper.c)。

烧录使用同目录的 [V22_Stepper_HAL_32K.hex](V22_Stepper_HAL_32K.hex)。J-Link 的 `SWDIO`、`SWCLK`、`GND` 和 `VTref` 分别接目标板 `PA13`、`PA14`、`GND` 和 `3V3`，目标板单独供电。2026-11-24 已通过 J-Link/SWD 以 1 MHz 烧录。回读 `0x08000000` 起的 8472 字节，与烧录镜像逐字节一致。

## 单轴台架接线实测

本次使用的 ULN 板上，`IN1` 控制现场记录为 `OUT4` 的插针。断开 `2-DM556H` 动力电源和 `PUL−` 信号线后，`IN1` 接地时该插针对地为 3.7 V、A 灯熄灭，接 STM32 的 `3V3` 时为 0.6 V、A 灯常亮。

用 `PA0 → ULN IN1`，将这个插针接到 `2-DM556H PUL−`。`PUL+` 接本次实测为 5.2 V 的稳压 5 V 信号电源正端，STM32、ULN 及信号电源负端共地。24 V 接驱动器动力电源端，电机两组绕组分别接驱动器的 `A+ / A−`、`B+ / B−`。驱动器面板的 `SW5–SW8` 依次设为 `OFF、OFF、ON、ON`，对应 1600 脉冲/圈。电流档按电机的额定相电流配置。

操作者实测确认，按下 STM32 复位键后，电机轴恰好转一圈并自动停止。台架试转时先脱开门板传动，因为上电和复位都会触发运动。
