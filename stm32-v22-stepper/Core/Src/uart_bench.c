#include "uart_bench.h"
#include "stepper.h"
#include "usart.h"
#include <stdbool.h>

enum {
    VERSION = 2,
    REQUEST_TYPE = 1,
    REPLY_TYPE = 2,
    HEADER_SIZE = 15,
    FRAME_OVERHEAD = HEADER_SIZE + 2,
    MAX_PAYLOAD = 24,
    REPLY_PAYLOAD = 19,
    REPLY_SIZE = FRAME_OVERHEAD + REPLY_PAYLOAD,
    FRAME_TIMEOUT_MS = 20,
    HEARTBEAT_TIMEOUT_MS = 500,
    RX_QUEUE_SIZE = 128,
    TX_QUEUE_SIZE = 8,
    TX_TIMEOUT_MS = 10,
    GET_STATUS = 1,
    HOME = 2,
    OPEN = 3,
    E_STOP = 4,
    CLEAR_FAULT = 5,
    BENCH_FLAGS = 0xE0, // High flag byte: bit 15 bench, bit 14 speed, bit 13 long OPEN.
};

typedef enum {
    STATUS = 0, ACK = 1, DONE = 2, REJECTED = 3, ABORTED = 4,
} Phase;

typedef enum {
    OK = 0, BAD_REQUEST = 1, UNSUPPORTED_AXIS = 2, NO_SESSION = 3,
    STALE_SEQ = 4, BUSY = 5, PRECONDITION = 6, SW_ESTOP = 7,
    LINK_LOSS = 12, TIMER_ERROR = 14, UART_ERROR = 15,
} Code;

typedef struct {
    uint8_t op;
    uint8_t axis;
    uint32_t sid;
    uint32_t seq;
} Request;

static uint8_t rx_byte;
static volatile uint8_t rx_queue[RX_QUEUE_SIZE];
static volatile uint8_t rx_head;
static volatile uint8_t rx_tail;
static volatile bool uart_error;
static uint8_t tx_queue[TX_QUEUE_SIZE][REPLY_SIZE];
static uint8_t tx_head;
static uint8_t tx_tail;
static bool tx_active;
static volatile bool tx_complete;
static uint32_t tx_started;

static uint8_t frame[FRAME_OVERHEAD + MAX_PAYLOAD];
static uint8_t frame_used;
static uint32_t frame_started;
static uint32_t session;
static uint32_t last_seq;
static uint32_t last_poll;
static bool have_poll;
static bool software_stop;
static Code fault;
static Request active;
static uint32_t last_motion_seq;
static Phase last_motion_phase;

static uint16_t Read16(const uint8_t *source)
{
    return (uint16_t)source[0] | ((uint16_t)source[1] << 8);
}

static uint32_t Read32(const uint8_t *source)
{
    return Read16(source) | ((uint32_t)Read16(source + 2) << 16);
}

static void Write32(uint8_t *dest, uint32_t value)
{
    for (uint8_t i = 0; i < 4; ++i) {
        dest[i] = (uint8_t)(value >> (8 * i));
    }
}

static uint16_t Crc16(const uint8_t *data, uint8_t size)
{
    uint16_t crc = 0xffff;
    while (size-- != 0) {
        crc ^= (uint16_t)*data++ << 8;
        for (uint8_t i = 0; i < 8; ++i) {
            crc = (uint16_t)((crc << 1) ^ ((crc & 0x8000) ? 0x1021 : 0));
        }
    }
    return crc;
}

static void Reply(const Request *request, Phase phase, Code code)
{
    uint8_t next = (tx_head + 1u) % TX_QUEUE_SIZE;
    if (next == tx_tail) {
        uart_error = true;
        return;
    }
    uint8_t *bytes = tx_queue[tx_head];
    bytes[0] = 0xaa;
    bytes[1] = 0x55;
    bytes[2] = VERSION;
    bytes[3] = REPLY_TYPE;
    bytes[4] = request->op;
    bytes[5] = request->axis;
    Write32(bytes + 6, request->sid);
    Write32(bytes + 10, request->seq);
    bytes[14] = REPLY_PAYLOAD;
    uint8_t *payload = bytes + HEADER_SIZE;
    payload[0] = phase;
    payload[1] = code;
    payload[2] = fault != OK ? 5 : (active.seq != 0 ? 4 : 2);
    payload[3] = software_stop ? (1 << 5) : 0;
    payload[4] = BENCH_FLAGS;
    payload[5] = fault;
    Write32(payload + 6, active.seq);
    Write32(payload + 10, last_motion_seq);
    payload[14] = last_motion_phase;
    Write32(payload + 15, 0);

    uint16_t crc = Crc16(bytes + 2, HEADER_SIZE + REPLY_PAYLOAD - 2);
    bytes[REPLY_SIZE - 2] = (uint8_t)crc;
    bytes[REPLY_SIZE - 1] = (uint8_t)(crc >> 8);
    tx_head = next;
}

static void ServiceTx(void)
{
    if (tx_active) {
        if (!tx_complete) {
            if (HAL_GetTick() - tx_started >= TX_TIMEOUT_MS) {
                uart_error = true;
            }
            return;
        }
        // HAL owns this frame until the transmission-complete interrupt.
        tx_tail = (tx_tail + 1u) % TX_QUEUE_SIZE;
        tx_active = false;
    }
    if (tx_tail != tx_head) {
        tx_complete = false;
        tx_started = HAL_GetTick();
        tx_active = HAL_UART_Transmit_IT(&huart1, tx_queue[tx_tail], REPLY_SIZE) == HAL_OK;
        if (!tx_active) {
            uart_error = true;
        }
    }
}

static void FinishMotion(Phase phase, Code code)
{
    Request finished = active;
    last_motion_seq = finished.seq;
    last_motion_phase = phase;
    active.seq = 0;
    Reply(&finished, phase, code);
}

static void InhibitMotion(Code cause)
{
    Stepper_Stop();
    fault = cause;
    have_poll = false;
    if (active.seq != 0) {
        FinishMotion(ABORTED, cause);
    }
}

static bool HeartbeatFresh(void)
{
    return have_poll && (HAL_GetTick() - last_poll) < HEARTBEAT_TIMEOUT_MS;
}

static Code CheckRequest(const Request *request, uint8_t size, const uint8_t *payload)
{
    if (request->seq == 0) {
        return BAD_REQUEST;
    }
    if (request->op == OPEN) {
        if (request->axis == 0 || request->axis > STEPPER_AXES_BOTH) {
            return UNSUPPORTED_AXIS;
        }
        if ((size != 3 && size != 5) || Read16(payload) == 0 ||
            Read16(payload) > STEPPER_MAX_PULSES ||
            payload[2] > STEPPER_AXES_BOTH) {
            return BAD_REQUEST;
        }
        if (size == 5) {
            uint16_t speed_hz = Read16(payload + 3);
            if (speed_hz < STEPPER_DEFAULT_HZ || speed_hz > STEPPER_MAX_HZ) {
                return BAD_REQUEST;
            }
        }
        return OK;
    }
    if (request->axis != 0) {
        return UNSUPPORTED_AXIS;
    }
    switch (request->op) {
    case GET_STATUS:
        return size == 1 && payload[0] <= 1 ? OK : BAD_REQUEST;
    case HOME:
    case E_STOP:
    case CLEAR_FAULT:
        return size == 0 ? OK : BAD_REQUEST;
    default:
        return BAD_REQUEST;
    }
}

static void BindSession(const Request *request)
{
    if (request->sid == 0 || request->seq != 1) {
        Reply(request, REJECTED, BAD_REQUEST);
    } else if (request->sid == session) {
        Reply(request, STATUS, OK);
    } else if (active.seq != 0) {
        Reply(request, REJECTED, BUSY);
    } else {
        session = request->sid;
        last_seq = request->seq;
        last_motion_seq = 0;
        last_motion_phase = STATUS;
        have_poll = false;
        Reply(request, STATUS, OK);
    }
}

static void HandleRequest(const Request *request, uint8_t size, const uint8_t *payload)
{
    Code validation = CheckRequest(request, size, payload);
    if (validation != OK) {
        Reply(request, REJECTED, validation);
        return;
    }
    if (request->op == E_STOP) {
        software_stop = true;
        InhibitMotion(SW_ESTOP);
        Reply(request, DONE, OK);
        return;
    }
    if (request->op == HOME) {
        Reply(request, REJECTED, PRECONDITION);
        return;
    }
    if (request->op == GET_STATUS && payload[0] == 1) {
        BindSession(request);
        return;
    }
    if (request->op == GET_STATUS && request->sid == 0) {
        Reply(request, STATUS, OK);
        return;
    }
    if (session == 0 || request->sid != session) {
        Reply(request, REJECTED, NO_SESSION);
        return;
    }
    if (request->seq <= last_seq) {
        Reply(request, REJECTED, STALE_SEQ);
        return;
    }
    last_seq = request->seq;
    if (request->op == GET_STATUS) {
        last_poll = HAL_GetTick();
        have_poll = true;
        Reply(request, STATUS, OK);
        return;
    }
    if (active.seq != 0) {
        Reply(request, REJECTED, BUSY);
        return;
    }
    if (request->op == CLEAR_FAULT) {
        fault = OK;
        software_stop = false;
        have_poll = false;
        Reply(request, DONE, OK);
        return;
    }
    if (fault != OK || !HeartbeatFresh()) {
        Reply(request, REJECTED, PRECONDITION);
        return;
    }

    uint16_t speed_hz = size == 5 ? Read16(payload + 3) : STEPPER_DEFAULT_HZ;
    if (Stepper_Start(request->axis, Read16(payload), payload[2], speed_hz) == HAL_OK) {
        active = *request;
        Reply(request, ACK, OK);
    } else {
        InhibitMotion(TIMER_ERROR);
        Reply(request, REJECTED, TIMER_ERROR);
    }
}

static void ReceiveByte(uint8_t byte)
{
    uint32_t now = HAL_GetTick();
    if (frame_used != 0 && (now - frame_started) >= FRAME_TIMEOUT_MS) {
        frame_used = 0;
    }
    if (frame_used == 0 || (frame_used == 1 && byte != 0x55)) {
        frame_used = 0;
        if (byte == 0xaa) {
            frame[frame_used++] = byte;
            frame_started = now;
        }
        return;
    }
    frame[frame_used++] = byte;
    if (frame_used == HEADER_SIZE && frame[14] > MAX_PAYLOAD) {
        frame_used = 0;
    } else if (frame_used >= FRAME_OVERHEAD && frame_used == FRAME_OVERHEAD + frame[14]) {
        uint8_t size = frame_used;
        frame_used = 0;
        if (frame[2] == VERSION && frame[3] == REQUEST_TYPE &&
            Crc16(frame + 2, size - 4) == Read16(frame + size - 2)) {
            Request request = {
                .op = frame[4], .axis = frame[5],
                .sid = Read32(frame + 6), .seq = Read32(frame + 10),
            };
            HandleRequest(&request, frame[14], frame + HEADER_SIZE);
        }
    }
}

HAL_StatusTypeDef UartBench_Init(void)
{
    return HAL_UART_Receive_IT(&huart1, &rx_byte, 1);
}

void UartBench_Poll(void)
{
    if (uart_error) {
        HAL_NVIC_DisableIRQ(USART1_IRQn);
        rx_tail = rx_head;
        frame_used = 0;
        HAL_UART_Abort(&huart1);
        tx_head = tx_tail = 0;
        tx_active = false;
        InhibitMotion(UART_ERROR);
        uart_error = UartBench_Init() != HAL_OK;
        HAL_NVIC_EnableIRQ(USART1_IRQn);
        return;
    }
    ServiceTx();
    if (uart_error) {
        return;
    }
    if (active.seq != 0 && !HeartbeatFresh()) {
        InhibitMotion(LINK_LOSS);
    }

    for (uint8_t count = 0; count < RX_QUEUE_SIZE && rx_tail != rx_head; ++count) {
        uint8_t byte = rx_queue[rx_tail];
        rx_tail = (rx_tail + 1u) % RX_QUEUE_SIZE;
        ReceiveByte(byte);
        if (uart_error) {
            return;
        }
    }
    if (active.seq != 0) {
        HAL_StatusTypeDef status = Stepper_Poll();
        if (status == HAL_OK) {
            FinishMotion(DONE, OK);
        } else if (status != HAL_BUSY) {
            InhibitMotion(TIMER_ERROR);
        }
    }
    ServiceTx();
}

void HAL_UART_TxCpltCallback(UART_HandleTypeDef *uart)
{
    if (uart == &huart1) {
        tx_complete = true;
    }
}

void HAL_UART_RxCpltCallback(UART_HandleTypeDef *uart)
{
    if (uart == &huart1) {
        uint8_t next = (rx_head + 1u) % RX_QUEUE_SIZE;
        if (next != rx_tail) {
            rx_queue[rx_head] = rx_byte;
            rx_head = next;
        } else {
            uart_error = true;
        }
        if (UartBench_Init() != HAL_OK) {
            uart_error = true;
        }
    }
}

void HAL_UART_ErrorCallback(UART_HandleTypeDef *uart)
{
    if (uart == &huart1) {
        uart_error = true;
    }
}
