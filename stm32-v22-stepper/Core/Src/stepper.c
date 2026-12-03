#include "stepper.h"
#include "main.h"
#include "tim.h"
#include <stdbool.h>

enum {
    DIR_SETUP_TICKS = 3,
    STEP_TIMEOUT_MS = 20,
    TIMER_HZ = 1000000,
    PULSE_HIGH_TICKS = 100,
};

static uint8_t active_axes;
static uint16_t remaining;
static uint16_t period_ticks;
static uint32_t round_started;
static bool first_round_started;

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

static HAL_StatusTypeDef StartPulseTimer(TIM_HandleTypeDef *timer)
{
    // PWM2 begins low and ends low at rollover. OPM stops the timer at
    // rollover, so each software start emits one full pulse.
    SET_BIT(timer->Instance->CR1, TIM_CR1_OPM);
    __HAL_TIM_SET_COUNTER(timer, 0);
    __HAL_TIM_SET_AUTORELOAD(timer, period_ticks - 1u);
    __HAL_TIM_SET_COMPARE(timer, TIM_CHANNEL_1, period_ticks - PULSE_HIGH_TICKS);

    // Transfer the compare value before exposing the timer output.
    HAL_StatusTypeDef status = HAL_TIM_GenerateEvent(timer, TIM_EVENTSOURCE_UPDATE);
    if (status != HAL_OK) {
        return status;
    }
    HAL_TIM_MspPostInit(timer);
    return HAL_TIM_PWM_Start(timer, TIM_CHANNEL_1);
}

void Stepper_Stop(void)
{
    HoldStepLow();
    HAL_TIM_PWM_Stop(&htim2, TIM_CHANNEL_1);
    HAL_TIM_PWM_Stop(&htim3, TIM_CHANNEL_1);
    active_axes = 0;
}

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
    period_ticks = (uint16_t)((TIMER_HZ + speed_hz - 1u) / speed_hz);
    HAL_GPIO_WritePin(STEPPER_DIR_GPIO_Port, STEPPER_DIR_Pin,
                      (direction_mask & STEPPER_AXIS_1) ? GPIO_PIN_SET : GPIO_PIN_RESET);
    HAL_GPIO_WritePin(STEPPER2_DIR_GPIO_Port, STEPPER2_DIR_Pin,
                      (direction_mask & STEPPER_AXIS_2) ? GPIO_PIN_SET : GPIO_PIN_RESET);
    active_axes = axes;
    remaining = pulses;
    round_started = HAL_GetTick();
    first_round_started = false;
    return HAL_OK;
}

HAL_StatusTypeDef Stepper_Poll(void)
{
    if (active_axes == 0) {
        return HAL_OK;
    }
    uint32_t elapsed = HAL_GetTick() - round_started;
    if (!first_round_started) {
        if (elapsed < DIR_SETUP_TICKS) {
            return HAL_BUSY;
        }
        HAL_StatusTypeDef status = HAL_OK;
        if (active_axes & STEPPER_AXIS_1) {
            status = StartPulseTimer(&htim2);
        }
        if (status == HAL_OK && (active_axes & STEPPER_AXIS_2)) {
            status = StartPulseTimer(&htim3);
        }
        if (status != HAL_OK) {
            Stepper_Stop();
            return status == HAL_BUSY ? HAL_ERROR : status;
        }
        first_round_started = true;
        round_started = HAL_GetTick();
        return HAL_BUSY;
    }

    // Rearm only after the current pulse on each selected axis has finished.
    if (((htim2.Instance->CR1 | htim3.Instance->CR1) & TIM_CR1_CEN) != 0) {
        if (elapsed >= STEP_TIMEOUT_MS) {
            Stepper_Stop();
            return HAL_TIMEOUT;
        }
        return HAL_BUSY;
    }
    if (--remaining == 0) {
        Stepper_Stop();
        return HAL_OK;
    }
    if (active_axes & STEPPER_AXIS_1) {
        __HAL_TIM_ENABLE(&htim2);
    }
    if (active_axes & STEPPER_AXIS_2) {
        __HAL_TIM_ENABLE(&htim3);
    }
    round_started = HAL_GetTick();
    return HAL_BUSY;
}
