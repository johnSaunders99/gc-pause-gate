public final class ForcePause {
    public static void main(String[] args) {
        // Exercise the real HotSpot log format without relying on allocation timing.
        System.gc();
    }
}
