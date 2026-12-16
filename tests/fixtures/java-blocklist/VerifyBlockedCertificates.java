import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.lang.reflect.Method;
import java.math.BigInteger;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.security.KeyStore;
import java.security.MessageDigest;
import java.security.cert.Certificate;
import java.security.cert.CertificateFactory;
import java.security.cert.X509Certificate;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collection;
import java.util.Enumeration;
import java.util.HashSet;
import java.util.List;
import java.util.Set;

/** Offline integration check of the selected JVM's actual denylist, not just its file contents. */
public class VerifyBlockedCertificates {
    // Like OpenJDK, infer the P-256, P-384, or P-521 group order from the ECDSA signature length.
    private static final BigInteger P256_ORDER = new BigInteger(
            "FFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551", 16);
    private static final BigInteger P384_ORDER = new BigInteger(
            "FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFC7634D81F4372DDF581A0DB248B0A77AECEC196ACCC52973", 16);
    private static final BigInteger P521_ORDER = new BigInteger(
            "01FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF"
                    + "FA51868783BF2F966B7FCC0148F709A5D03BB5C9B8899C47AEBB6FB71E91386409", 16);

    public static void main(String[] args) throws Exception {
        CertificateFactory factory = CertificateFactory.getInstance("X.509");
        Collection<? extends Certificate> certificates;
        try (InputStream input = Files.newInputStream(Paths.get(args[0]))) {
            certificates = factory.generateCertificates(input);
        }
        Method isUntrusted = Class.forName("sun.security.util.UntrustedCertificates")
                .getMethod("isUntrusted", X509Certificate.class);
        Set<String> actual = new HashSet<>();
        int expected = 0;
        for (Certificate certificate : certificates) {
            List<byte[]> encodings = encodings((X509Certificate) certificate);
            expected += encodings.size();
            for (byte[] encoding : encodings) {
                // Parsing each encoding shows the JVM accepts it, so the denylist must block it too.
                Certificate variant = factory.generateCertificate(new ByteArrayInputStream(encoding));
                StringBuilder fingerprint = new StringBuilder();
                for (byte value : MessageDigest.getInstance("SHA-256").digest(variant.getEncoded())) {
                    fingerprint.append(String.format("%02X", value & 0xff));
                }
                actual.add(fingerprint.toString());
                if (!Boolean.TRUE.equals(isUntrusted.invoke(null, variant))) {
                    throw new AssertionError("JVM does not block " + fingerprint);
                }
            }
        }
        if (certificates.isEmpty() || actual.size() != expected) {
            throw new AssertionError("Expected a nonempty bundle of distinct certificate encodings");
        }

        // A normal trust anchor must still be accepted by the denylist check.
        KeyStore roots = KeyStore.getInstance(KeyStore.getDefaultType());
        try (InputStream input = Files.newInputStream(Paths.get(System.getProperty("java.home"), "lib", "security", "cacerts"))) {
            roots.load(input, "changeit".toCharArray());
        }
        boolean foundControl = false;
        Enumeration<String> aliases = roots.aliases();
        while (aliases.hasMoreElements() && !foundControl) {
            foundControl = Boolean.FALSE.equals(isUntrusted.invoke(null, roots.getCertificate(aliases.nextElement())));
        }
        if (!foundControl) {
            throw new AssertionError("No unaffected trust anchor passed the control check");
        }
        System.out.println("Actual JVM blocks all " + actual.size() + " encodings of " + certificates.size()
                + " compromised certificates; unaffected-root control passed.");
    }

    /**
     * Re-encode a certificate the ways OpenJDK's blocked.certs covers, independently of the Python script: with NULL
     * or absent signature algorithm parameters and, for ECDSA, with an (r, s) or (r, n - s) signature.
     */
    private static List<byte[]> encodings(X509Certificate certificate) throws Exception {
        List<byte[]> parts = elements(contents(certificate.getEncoded()));
        List<byte[]> algorithm = elements(contents(parts.get(1)));
        byte[] alternateAlgorithm = algorithm.size() == 1
                ? encode(0x30, concat(algorithm.get(0), new byte[] {0x05, 0x00}))
                : encode(0x30, algorithm.get(0));
        List<byte[]> signatures = new ArrayList<>();
        signatures.add(parts.get(2));
        if (certificate.getSigAlgName().contains("ECDSA")) {
            byte[] bits = contents(parts.get(2));
            byte[] value = Arrays.copyOfRange(bits, 1, bits.length);
            List<byte[]> integers = elements(contents(value));
            BigInteger order = value.length >= 135 ? P521_ORDER : value.length >= 100 ? P384_ORDER : P256_ORDER;
            BigInteger s = new BigInteger(contents(integers.get(1)));
            byte[] sequence = encode(0x30, concat(integers.get(0), encode(0x02, s.negate().mod(order).toByteArray())));
            signatures.add(encode(0x03, concat(new byte[] {0x00}, sequence)));
        }
        List<byte[]> encodings = new ArrayList<>();
        for (byte[] algorithmIdentifier : Arrays.asList(parts.get(1), alternateAlgorithm)) {
            for (byte[] signature : signatures) {
                encodings.add(encode(0x30, concat(parts.get(0), algorithmIdentifier, signature)));
            }
        }
        if (!Arrays.equals(encodings.get(0), certificate.getEncoded())) {
            throw new AssertionError("Could not re-encode " + certificate.getSubjectX500Principal());
        }
        return encodings;
    }

    /** Return the contents of a definite-length DER element. */
    private static byte[] contents(byte[] element) {
        int[] bounds = bounds(element, 0);
        return Arrays.copyOfRange(element, bounds[0], bounds[1]);
    }

    /** Split DER contents into the complete encodings of their elements. */
    private static List<byte[]> elements(byte[] contents) {
        List<byte[]> elements = new ArrayList<>();
        for (int offset = 0; offset < contents.length; ) {
            int end = bounds(contents, offset)[1];
            elements.add(Arrays.copyOfRange(contents, offset, end));
            offset = end;
        }
        return elements;
    }

    /** Return the start and end offsets of the contents of the DER element at offset. */
    private static int[] bounds(byte[] data, int offset) {
        int length = data[offset + 1] & 0xff;
        int start = offset + 2;
        if (length > 0x7f) {
            int size = length & 0x7f;
            length = 0;
            for (int index = 0; index < size; index++) {
                length = (length << 8) | (data[start++] & 0xff);
            }
        }
        return new int[] {start, start + length};
    }

    /** Encode contents as a DER element, using the shortest length form. */
    private static byte[] encode(int tag, byte[] contents) {
        ByteArrayOutputStream output = new ByteArrayOutputStream();
        output.write(tag);
        if (contents.length < 0x80) {
            output.write(contents.length);
        } else {
            byte[] length = BigInteger.valueOf(contents.length).toByteArray();
            int sign = length[0] == 0 ? 1 : 0;
            output.write(0x80 | (length.length - sign));
            output.write(length, sign, length.length - sign);
        }
        output.write(contents, 0, contents.length);
        return output.toByteArray();
    }

    private static byte[] concat(byte[]... parts) {
        ByteArrayOutputStream output = new ByteArrayOutputStream();
        for (byte[] part : parts) {
            output.write(part, 0, part.length);
        }
        return output.toByteArray();
    }
}
