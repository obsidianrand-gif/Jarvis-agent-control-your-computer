package app.jarvis.companion.network

import android.content.Context
import android.security.KeyPairGeneratorSpec
import android.security.keystore.KeyProperties
import okhttp3.OkHttpClient
import java.io.FileInputStream
import java.math.BigInteger
import java.net.URI
import java.security.KeyStore
import java.security.PrivateKey
import java.util.Calendar
import java.util.UUID
import java.util.concurrent.TimeUnit
import javax.net.ssl.KeyManagerFactory
import javax.net.ssl.SSLContext
import javax.net.ssl.TrustManagerFactory
import javax.net.ssl.X509TrustManager
import javax.security.auth.x500.X500Principal

data class TlsMaterial(
    val sslContext: SSLContext,
    val trustManager: X509TrustManager,
)

/** Supplies in-memory TLS material; implementations must never log private keys or passwords. */
interface TunnelCredentials {
    fun tlsMaterial(): TlsMaterial
}

/**
 * File-backed credentials for development or a custom keystore. Passwords are constructor
 * arguments and are never persisted by this class. Android Keystore is preferred for production.
 */
class KeyStoreTunnelCredentials(
    private val clientPkcs12Path: String,
    private val clientPassword: String,
    private val trustStorePath: String,
    private val trustStorePassword: String? = null,
    private val trustStoreType: String = KeyStore.getDefaultType(),
) : TunnelCredentials {
    private val material by lazy { loadMaterial() }

    override fun tlsMaterial(): TlsMaterial = material

    private fun loadMaterial(): TlsMaterial {
        val clientStore = KeyStore.getInstance("PKCS12")
        FileInputStream(clientPkcs12Path).use { input ->
            clientStore.load(input, clientPassword.toCharArray())
        }
        val keyManagers = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm())
        keyManagers.init(clientStore, clientPassword.toCharArray())
        val trustStore = KeyStore.getInstance(trustStoreType)
        FileInputStream(trustStorePath).use { input ->
            trustStore.load(input, trustStorePassword?.toCharArray())
        }
        val trustManagers = TrustManagerFactory.getInstance(
            TrustManagerFactory.getDefaultAlgorithm(),
        ).apply { init(trustStore) }.trustManagers
        return createTlsMaterial(keyManagers, trustManagers)
    }
}

/**
 * Uses a private key and certificate chain generated in Android Keystore. The server must trust
 * the corresponding certificate. An optional private trust store can be supplied for a Tailscale
 * CA; otherwise the Android system trust roots are used.
 */
class AndroidKeyStoreTunnelCredentials(
    context: Context,
    private val alias: String,
    private val trustStorePath: String? = null,
    private val trustStorePassword: CharArray? = null,
    private val trustStoreType: String = KeyStore.getDefaultType(),
) : TunnelCredentials {
    private val appContext = context.applicationContext
    private val keyStore = KeyStore.getInstance("AndroidKeyStore").apply { load(null, null) }
    private val material by lazy { loadMaterial() }

    override fun tlsMaterial(): TlsMaterial = material

    private fun loadMaterial(): TlsMaterial {
        require(alias.isNotBlank()) { "Android Keystore alias is required" }
        if (!keyStore.containsAlias(alias)) {
            throw IllegalStateException("JARVIS device key is not provisioned")
        }
        val privateKey = keyStore.getKey(alias, null) as? PrivateKey
            ?: throw IllegalStateException("JARVIS device private key is unavailable")
        val chain = keyStore.getCertificateChain(alias)
            ?: throw IllegalStateException("JARVIS device certificate is unavailable")
        // This random password protects only the in-memory PKCS12 wrapper, not a stored secret.
        val password = UUID.randomUUID().toString().toCharArray()
        val clientStore = KeyStore.getInstance("PKCS12").apply {
            load(null, null)
            setKeyEntry(alias, privateKey, password, chain)
        }
        val keyManagers = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm())
        keyManagers.init(clientStore, password)
        val trustManagers = if (trustStorePath == null) {
            defaultTrustManagers()
        } else {
            val trustStore = KeyStore.getInstance(trustStoreType)
            FileInputStream(trustStorePath).use { input ->
                trustStore.load(input, trustStorePassword)
            }
            TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm())
                .apply { init(trustStore) }.trustManagers
        }
        return createTlsMaterial(keyManagers, trustManagers)
    }

    companion object {
        /** Generate a device key only when an operator explicitly provisions the alias. */
        @JvmStatic
        fun ensureKeyPair(context: Context, alias: String) {
            require(alias.isNotBlank()) { "Android Keystore alias is required" }
            val store = KeyStore.getInstance("AndroidKeyStore").apply { load(null, null) }
            if (store.containsAlias(alias)) return
            val start = Calendar.getInstance()
            val end = Calendar.getInstance().apply { add(Calendar.YEAR, 2) }
            val specification = KeyPairGeneratorSpec.Builder(context)
                .setAlias(alias)
                .setSubject(X500Principal("CN=JARVIS Android Device"))
                .setSerialNumber(BigInteger.ONE)
                .setStartDate(start.time)
                .setEndDate(end.time)
                .setKeyType(KeyProperties.KEY_ALGORITHM_RSA)
                .setKeySize(2048)
                .build()
            val generator = java.security.KeyPairGenerator.getInstance(
                KeyProperties.KEY_ALGORITHM_RSA,
                "AndroidKeyStore",
            )
            generator.initialize(specification)
            generator.generateKeyPair()
        }
    }
}

fun validateWebSocketEndpoint(endpoint: String): String {
    val uri = try {
        URI(endpoint)
    } catch (exception: Exception) {
        throw IllegalArgumentException("Invalid WebSocket endpoint", exception)
    }
    require(uri.scheme.equals("wss", ignoreCase = true)) { "Tailscale transport requires wss://" }
    require(!uri.host.isNullOrBlank()) { "WebSocket host is required" }
    require(uri.userInfo == null) { "Credentials must not be embedded in the endpoint" }
    require(uri.fragment == null) { "WebSocket endpoint fragments are not allowed" }
    return endpoint
}

fun newMutualTlsClient(credentials: TunnelCredentials): OkHttpClient {
    val material = credentials.tlsMaterial()
    return OkHttpClient.Builder()
        .sslSocketFactory(material.sslContext.socketFactory, material.trustManager)
        .connectTimeout(15, TimeUnit.SECONDS)
        .writeTimeout(15, TimeUnit.SECONDS)
        // WebSocket reads are long-lived; request writes still have a bounded timeout.
        .readTimeout(0, TimeUnit.SECONDS)
        .build()
}

private fun defaultTrustManagers(): Array<javax.net.ssl.TrustManager> {
    val factory = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm())
    factory.init(null as KeyStore?)
    return factory.trustManagers
}

private fun createTlsMaterial(
    keyManagers: KeyManagerFactory,
    trustManagers: Array<javax.net.ssl.TrustManager>,
): TlsMaterial {
    val trustManager = trustManagers.filterIsInstance<X509TrustManager>().firstOrNull()
        ?: throw IllegalStateException("No X.509 trust manager is available")
    val context = SSLContext.getInstance("TLS")
    context.init(keyManagers.keyManagers, trustManagers, null)
    return TlsMaterial(context, trustManager)
}
