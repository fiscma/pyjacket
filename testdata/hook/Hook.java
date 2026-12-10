import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardOpenOption;
import java.time.Instant;

/**
 * Test app for the integration tests. Writes to hook.txt in the working
 * directory (a relative path on purpose, so it also proves the working
 * directory isn't System32).
 *
 * The shutdown hook takes 5 seconds, like a real app draining connections.
 * Creating a file named "crash" in the working directory makes the JVM halt
 * with exit code 3, skipping hooks, to simulate a hard crash.
 */
public class Hook {
    static final Path MARKER = Path.of("hook.txt");
    static final Path CRASH = Path.of("crash");

    // Set once the shutdown hook starts, so ticks stop and the console output
    // after a stop request is only the hook's.
    static volatile boolean stopping = false;

    public static void main(String[] args) throws Exception {
        Runtime.getRuntime().addShutdownHook(new Thread(() -> {
            try {
                stopping = true;
                log("hook started");
                System.out.println("hook started");
                Thread.sleep(5000);
                log("hook finished");
                System.out.println("hook finished");
            } catch (Exception e) {
                e.printStackTrace();
            }
        }));

        log("started pid " + ProcessHandle.current().pid());
        log("args " + String.join(" ", args));
        log("prop " + System.getProperty("pyjacket.test", ""));
        System.out.println("running in " + Path.of("").toAbsolutePath());

        int tick = 0;
        while (true) {
            Thread.sleep(1000);
            if (!stopping) System.out.println("tick " + ++tick);
            if (Files.deleteIfExists(CRASH)) {
                log("crashing");
                Runtime.getRuntime().halt(3);
            }
        }
    }

    static synchronized void log(String msg) throws IOException {
        Files.writeString(MARKER, Instant.now() + " " + msg + System.lineSeparator(),
                StandardOpenOption.CREATE, StandardOpenOption.APPEND);
    }
}
