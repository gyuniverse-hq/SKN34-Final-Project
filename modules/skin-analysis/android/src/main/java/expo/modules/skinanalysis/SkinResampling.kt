package expo.modules.skinanalysis

import kotlin.math.abs
import kotlin.math.max
import kotlin.math.min

internal object SkinResampling {
  fun normalize(bytes: ByteArray, size: Int = 256,
                mean: FloatArray = floatArrayOf(.485f, .456f, .406f),
                std: FloatArray = floatArrayOf(.229f, .224f, .225f)): FloatArray {
    require(bytes.size == size * size * 3 && mean.size == 3 && std.size == 3)
    return FloatArray(3 * size * size) { index ->
      val channel = index / (size * size)
      ((bytes[(index % (size * size)) * 3 + channel].toInt() and 255) / 255f - mean[channel]) / std[channel]
    }
  }

  // Separable triangular resampling with scale-aware support, intermediate uint8
  // rounding and 22-bit coefficients reproduces Pillow's RGB bilinear antialiasing.
  // Android Bitmap scaling lacks this downsampling contract.
  private data class Weights(val start: Int, val coefficients: IntArray)
  private fun weights(input: Int, size: Int): List<Weights> = List(size) { out ->
    val scale = input / size.toDouble()
    val support = max(1.0, scale)
    val center = (out + .5) * scale
    val first = max(0, (center - support + .5).toInt())
    val last = min(input, (center + support + .5).toInt())
    val raw = DoubleArray(last - first) { i -> max(0.0, 1.0 - abs((first + i - center + .5) / support)) }
    val sum = raw.sum()
    Weights(first, IntArray(raw.size) { i -> (raw[i] / sum * (1 shl 22) + .5).toInt() })
  }

  fun resize(source: ByteArray, width: Int, height: Int, size: Int = 256): ByteArray {
    require(size > 0 && source.size == width * height * 3)
    val horizontal = if (width == size) source else ByteArray(height * size * 3).also { target ->
      val kernels = weights(width, size)
      for (y in 0 until height) for (x in 0 until size) for (c in 0..2) {
        val kernel = kernels[x]
        var value = 1 shl 21
        kernel.coefficients.forEachIndexed { i, coefficient ->
          value += (source[(y * width + kernel.start + i) * 3 + c].toInt() and 255) * coefficient
        }
        target[(y * size + x) * 3 + c] = (value shr 22).coerceIn(0, 255).toByte()
      }
    }
    if (height == size) return horizontal
    val kernels = weights(height, size)
    return ByteArray(size * size * 3).also { target ->
      for (y in 0 until size) for (x in 0 until size) for (c in 0..2) {
        val kernel = kernels[y]
        var value = 1 shl 21
        kernel.coefficients.forEachIndexed { i, coefficient ->
          value += (horizontal[((kernel.start + i) * size + x) * 3 + c].toInt() and 255) * coefficient
        }
        target[(y * size + x) * 3 + c] = (value shr 22).coerceIn(0, 255).toByte()
      }
    }
  }

  /** v4.1 acne: full-frame RGB → Pillow 256 → Pillow 224 with acne mean/std. */
  fun acneNormalize(rgb: ByteArray, width: Int, height: Int): FloatArray {
    val square = resize(rgb, width, height, 256)
    val cropped = resize(square, 256, 256, 224)
    return normalize(cropped, 224,
      floatArrayOf(.45815152f, .361242f, .29348266f),
      floatArrayOf(.2814769f, .226306f, .20132513f))
  }
}
