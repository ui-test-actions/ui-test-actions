package dev.uitestactions.phonerelay

import java.nio.ByteBuffer
import java.nio.ByteOrder

/**
 * Wire-compatible with `remote_device.py` FRAME_HEADER (`!BII`):
 *   [1B frameType][4B uint32 streamId][4B uint32 payloadLength][payload...]
 */
object RelayProtocol {
    const val HEADER_BYTES = 9
    const val MAX_PAYLOAD_BYTES = 256 * 1024

    const val FRAME_AUTH: Byte = 0x01
    const val FRAME_AUTH_OK: Byte = 0x02
    const val FRAME_AUTH_DENY: Byte = 0x03
    const val FRAME_OPEN: Byte = 0x04
    const val FRAME_OPEN_OK: Byte = 0x05
    const val FRAME_OPEN_ERR: Byte = 0x06
    const val FRAME_DATA: Byte = 0x07
    const val FRAME_CLOSE: Byte = 0x08
    const val FRAME_PING: Byte = 0x09
    const val FRAME_PONG: Byte = 0x0A
    const val FRAME_REVOKE: Byte = 0x0B

    data class Frame(val type: Byte, val streamId: Int, val payload: ByteArray)

    fun encode(type: Byte, streamId: Int, payload: ByteArray = ByteArray(0)): ByteArray {
        require(payload.size <= MAX_PAYLOAD_BYTES) { "Payload exceeds $MAX_PAYLOAD_BYTES bytes" }
        val buf = ByteBuffer.allocate(HEADER_BYTES + payload.size).order(ByteOrder.BIG_ENDIAN)
        buf.put(type)
        buf.putInt(streamId)
        buf.putInt(payload.size)
        if (payload.isNotEmpty()) buf.put(payload)
        return buf.array()
    }

    fun decode(raw: ByteArray): Frame {
        require(raw.size >= HEADER_BYTES) { "Truncated relay frame" }
        val buf = ByteBuffer.wrap(raw).order(ByteOrder.BIG_ENDIAN)
        val type = buf.get()
        val streamId = buf.int
        val len = buf.int
        require(len in 0..MAX_PAYLOAD_BYTES && raw.size == HEADER_BYTES + len) {
            "Malformed relay frame length: $len"
        }
        val payload = ByteArray(len)
        if (len > 0) buf.get(payload)
        return Frame(type, streamId, payload)
    }
}
