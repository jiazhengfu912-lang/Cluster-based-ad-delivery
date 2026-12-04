#include "stepper.h"
#include "main.h"
#include "tim.h"
#include <stdbool.h>

enum {
    DIR_SETUP_TICKS = 3,
    STEP_TIMEOUT_MS = 20,
    TIMER_HZ = 1000000,
    PULSE_HIGH_TICKS = 100,
    RAMP_START_HZ = 100,
    RAMP_ACCELERATION = 800, // 加减速，单位为脉冲/秒²。
};

static volatile uint8_t active_axes;
static uint8_t pending_axes;
static uint16_t total_pulses;
static uint16_t remaining;
static uint16_t target_period;
static uint32_t target_speed_squared;
static volatile uint32_t round_started;
static bool waiting_for_direction;

// 把两路 STEP 切回普通输出并保持低电平。
static void HoldStepLow(void)
{
    GPIO_InitTypeDef pin = {
        .Pin = GPIO_PIN_0 | GPIO_PIN_6,
        .Mode = GPIO_MODE_OUTPUT_PP,
        .Pull = GPIO_NOPULL,
        .Speed = GPIO_SPEED_FREQ_LOW,
    };
    HAL_GPIO_WritePin(GPIOA, pin.Pin, GPIO_PIN_RESET);
    HAL_GPIO_Init(GPIOA, &pin);
}

// 按当前步数计算周期，起步和减速使用对称曲线。
static uint16_t PulsePeriod(uint16_t index)
{
    uint16_t to_end = total_pulses - index - 1u;
    uint16_t ramp_steps = index < to_end ? index : to_end;
    uint32_t speed_squared = RAMP_START_HZ * RAMP_START_HZ +
                             2u * RAMP_ACCELERATION * ramp_steps;
    if (speed_squared >= target_speed_squared) {
        return target_period;
    }

    // 平方根向下取整，避免实际频率超过计算值。
    uint16_t speed = 0;
    for (uint16_t bit = 512; bit != 0; bit >>= 1) {
        uint16_t candidate = speed | bit;
        if ((uint32_t)candidate * candidate <= speed_squared) {
            speed = candidate;
        }
    }
    return (uint16_t)((TIMER_HZ + speed - 1u) / speed);
}

// 预装载下一周期，正常脉冲保持固定高电平宽度。
static void PreloadPulse(TIM_HandleTypeDef *timer, uint16_t period)
{
    if (period == 0) {
        // 0 表示最后一个脉冲结束后停在低电平。
        __HAL_TIM_SET_COMPARE(timer, TIM_CHANNEL_1, UINT16_MAX);
        SET_BIT(timer->Instance->CR1, TIM_CR1_OPM);
        return;
    }
    __HAL_TIM_SET_AUTORELOAD(timer, period - 1u);
    __HAL_TIM_SET_COMPARE(timer, TIM_CHANNEL_1, period - PULSE_HIGH_TICKS);
}

// 装载首个周期，后续周期在定时器更新时自动切换。
static HAL_StatusTypeDef PreparePulseTimer(TIM_HandleTypeDef *timer, uint16_t next_period)
{
    CLEAR_BIT(timer->Instance->CR1, TIM_CR1_OPM);
    SET_BIT(timer->Instance->CR1, TIM_CR1_URS);
    PreloadPulse(timer, TIMER_HZ / RAMP_START_HZ);
    if (HAL_TIM_GenerateEvent(timer, TIM_EVENTSOURCE_UPDATE) != HAL_OK) {
        return HAL_ERROR;
    }
    PreloadPulse(timer, next_period);
    __HAL_TIM_CLEAR_FLAG(timer, TIM_FLAG_UPDATE);
    HAL_TIM_MspPostInit(timer);
    __HAL_TIM_ENABLE_IT(timer, TIM_IT_UPDATE);
    return HAL_OK;
}

// 停止两轴定时器，并在退出前拉低 STEP。
void Stepper_Stop(void)
{
    uint32_t irq_state = __get_PRIMASK();
    __disable_irq();
    active_axes = 0;
    pending_axes = 0;
    __HAL_TIM_DISABLE_IT(&htim2, TIM_IT_UPDATE);
    __HAL_TIM_DISABLE_IT(&htim3, TIM_IT_UPDATE);
    CLEAR_BIT(htim2.Instance->CR1, TIM_CR1_CEN);
    CLEAR_BIT(htim3.Instance->CR1, TIM_CR1_CEN);
    HoldStepLow();
    HAL_TIM_PWM_Stop(&htim2, TIM_CHANNEL_1);
    HAL_TIM_PWM_Stop(&htim3, TIM_CHANNEL_1);
    __HAL_TIM_CLEAR_FLAG(&htim2, TIM_FLAG_UPDATE);
    __HAL_TIM_CLEAR_FLAG(&htim3, TIM_FLAG_UPDATE);
    __set_PRIMASK(irq_state);
}

// 校验参数、设置方向，等待主循环启动选中的轴。
HAL_StatusTypeDef Stepper_Start(uint8_t axes, uint16_t pulses, uint8_t direction_mask,
                               uint16_t speed_hz)
{
    if (active_axes != 0) {
        return HAL_BUSY;
    }
    if (axes == 0 || axes > STEPPER_AXES_BOTH || pulses == 0 ||
        pulses > STEPPER_MAX_PULSES || direction_mask > STEPPER_AXES_BOTH ||
        speed_hz < STEPPER_DEFAULT_HZ || speed_hz > STEPPER_MAX_HZ) {
        return HAL_ERROR;
    }
    HAL_GPIO_WritePin(STEPPER_DIR_GPIO_Port, STEPPER_DIR_Pin,
                      (direction_mask & STEPPER_AXIS_1) ? GPIO_PIN_SET : GPIO_PIN_RESET);
    HAL_GPIO_WritePin(STEPPER2_DIR_GPIO_Port, STEPPER2_DIR_Pin,
                      (direction_mask & STEPPER_AXIS_2) ? GPIO_PIN_SET : GPIO_PIN_RESET);
    target_speed_squared = (uint32_t)speed_hz * speed_hz;
    target_period = (uint16_t)((TIMER_HZ + speed_hz - 1u) / speed_hz);
    total_pulses = pulses;
    remaining = pulses;
    round_started = HAL_GetTick();
    waiting_for_direction = true;
    active_axes = axes;
    return HAL_OK;
}

// 等待 DIR 稳定后启动 PWM，并检查运动完成或超时。
HAL_StatusTypeDef Stepper_Poll(void)
{
    if (active_axes == 0) {
        return HAL_OK;
    }
    uint32_t elapsed = HAL_GetTick() - round_started;
    if (waiting_for_direction) {
        if (elapsed < DIR_SETUP_TICKS) {
            return HAL_BUSY;
        }
        uint16_t next_period = total_pulses > 1 ? PulsePeriod(1) : 0;
        HAL_StatusTypeDef status = HAL_OK;
        if (active_axes & STEPPER_AXIS_1) {
            status = PreparePulseTimer(&htim2, next_period);
        }
        if (status == HAL_OK && (active_axes & STEPPER_AXIS_2)) {
            status = PreparePulseTimer(&htim3, next_period);
        }
        uint32_t irq_state = __get_PRIMASK();
        __disable_irq();
        pending_axes = active_axes;
        waiting_for_direction = false;
        round_started = HAL_GetTick();
        if (status == HAL_OK && (active_axes & STEPPER_AXIS_1)) {
            status = HAL_TIM_PWM_Start(&htim2, TIM_CHANNEL_1);
        }
        if (status == HAL_OK && (active_axes & STEPPER_AXIS_2)) {
            status = HAL_TIM_PWM_Start(&htim3, TIM_CHANNEL_1);
        }
        if (status != HAL_OK) {
            Stepper_Stop();
        }
        __set_PRIMASK(irq_state);
        return status == HAL_OK ? HAL_BUSY : HAL_ERROR;
    }

    if (elapsed >= STEP_TIMEOUT_MS) {
        uint32_t irq_state = __get_PRIMASK();
        __disable_irq();
        if (active_axes != 0 && HAL_GetTick() - round_started >= STEP_TIMEOUT_MS) {
            Stepper_Stop();
            __set_PRIMASK(irq_state);
            return HAL_TIMEOUT;
        }
        __set_PRIMASK(irq_state);
    }
    return active_axes != 0 ? HAL_BUSY : HAL_OK;
}

// 选中的轴都完成当前周期后，将剩余步数减一。
void HAL_TIM_PeriodElapsedCallback(TIM_HandleTypeDef *timer)
{
    if (timer != &htim2 && timer != &htim3) {
        return;
    }
    // TIM2 和 TIM3 抢占优先级相同，共用本轮完成标志。
    uint8_t axis = timer == &htim2 ? STEPPER_AXIS_1 : STEPPER_AXIS_2;
    if ((pending_axes & axis) == 0) {
        return;
    }
    pending_axes &= (uint8_t)~axis;
    if (pending_axes != 0) {
        return;
    }

    if (--remaining == 0) {
        Stepper_Stop();
        return;
    }

    // 硬件已切换到预装载的周期，这里准备再下一个周期。
    uint16_t period = remaining > 1 ? PulsePeriod(total_pulses - remaining + 1u) : 0;
    pending_axes = active_axes;
    if (active_axes & STEPPER_AXIS_1) {
        PreloadPulse(&htim2, period);
    }
    if (active_axes & STEPPER_AXIS_2) {
        PreloadPulse(&htim3, period);
    }
    round_started = HAL_GetTick();
}
