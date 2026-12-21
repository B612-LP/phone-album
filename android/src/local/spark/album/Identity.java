package local.spark.album;

import android.content.Context;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.AtomicFile;
import org.json.JSONObject;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.security.*;
import java.security.spec.ECGenParameterSpec;
import java.util.Date;
import javax.net.ssl.KeyManagerFactory;
import javax.net.ssl.SSLContext;
import javax.security.auth.x500.X500Principal;

/** The certificate's private key never leaves AndroidKeyStore. The USB pairing
 * file contains only its public pin and a random, revocable bearer token. */
final class Identity {
    private static final String STORE = "AndroidKeyStore";
    private static final String ALIAS = "phone-album-v1";
    final SSLContext tls;
    final String token;

    private Identity(SSLContext tls, String token) {
        this.tls = tls;
        this.token = token;
    }

    static synchronized Identity load(Context app) throws Exception {
        KeyStore store = KeyStore.getInstance(STORE);
        store.load(null);
        if (!store.containsAlias(ALIAS)) {
            KeyPairGenerator gen = KeyPairGenerator.getInstance(KeyProperties.KEY_ALGORITHM_EC, STORE);
            gen.initialize(new KeyGenParameterSpec.Builder(ALIAS,
                    KeyProperties.PURPOSE_SIGN | KeyProperties.PURPOSE_VERIFY)
                    .setAlgorithmParameterSpec(new ECGenParameterSpec("secp256r1"))
                    .setDigests(KeyProperties.DIGEST_NONE, KeyProperties.DIGEST_SHA256,
                            KeyProperties.DIGEST_SHA384, KeyProperties.DIGEST_SHA512)
                    .setCertificateSubject(new X500Principal("CN=Phone Album"))
                    .setCertificateNotBefore(new Date(1577836800000L))
                    .setCertificateNotAfter(new Date(2524608000000L))
                    .build());
            gen.generateKeyPair();
        }
        String pin = hex(MessageDigest.getInstance("SHA-256").digest(store.getCertificate(ALIAS).getEncoded()));
        KeyManagerFactory keys = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm());
        keys.init(store, null);
        SSLContext tls = SSLContext.getInstance("TLS");
        tls.init(keys.getKeyManagers(), null, null);
        AtomicFile file = new AtomicFile(new File(app.getFilesDir(), "pair.json"));
        if (file.getBaseFile().isFile()) {
            JSONObject json = new JSONObject(new String(file.readFully(), StandardCharsets.UTF_8));
            String token = json.optString("token");
            if (pin.equals(json.optString("sha256")) && token.matches("[0-9a-f]{64}")) {
                return new Identity(tls, token);
            }
        }
        byte[] random = new byte[32];
        new SecureRandom().nextBytes(random);
        String token = hex(random);
        JSONObject pairing = new JSONObject().put("sha256", pin).put("token", token);
        FileOutputStream stream = file.startWrite();
        try {
            stream.write(pairing.toString().getBytes(StandardCharsets.UTF_8));
            file.finishWrite(stream);
        } catch (IOException e) {
            file.failWrite(stream);
            throw e;
        }
        return new Identity(tls, token);
    }

    private static String hex(byte[] bytes) {
        StringBuilder out = new StringBuilder(bytes.length * 2);
        for (byte b : bytes) {
            out.append(Character.forDigit((b & 255) >>> 4, 16));
            out.append(Character.forDigit(b & 15, 16));
        }
        return out.toString();
    }
}
