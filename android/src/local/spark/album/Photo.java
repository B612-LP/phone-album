package local.spark.album;

import java.util.Locale;

final class Photo {
    private Photo() {}

    static boolean visible(String path, String name) {
        return path != null && !path.startsWith(".") && !path.contains("/.")
                && name != null && !name.isEmpty() && !name.startsWith(".") && !name.contains("/");
    }

    static String kind(String path, boolean download) {
        if (download) return "other";
        switch (path.toLowerCase(Locale.ROOT)) {
            case "dcim/camera/": case "dcim/相机/": case "dcim/100media/": case "pictures/camera/":
                return "camera";
            case "screenshots/": case "pictures/screenshots/": case "dcim/screenshots/":
            case "pictures/screenshot/": case "dcim/screenshot/": case "pictures/屏幕截图/":
            case "dcim/屏幕截图/": case "pictures/截屏/": case "dcim/截屏/":
                return "screenshot";
            default: return "other";
        }
    }

    static int[] clipSize(int width, int height) {
        if (width <= 0 || height <= 0) throw new IllegalArgumentException("Empty image");
        double scale = Math.min(1.0, 2560.0 / Math.max(width, height));
        return new int[] {Math.max(1, (int)Math.round(width * scale)),
                          Math.max(1, (int)Math.round(height * scale))};
    }

    /** Accept only canonical numeric IDs; never use request data as a path or SQL. */
    static long id(String value) {
        if (value.isEmpty() || value.length() > 19 || value.charAt(0) == '0') return -1;
        long result = 0;
        for (int i = 0; i < value.length(); ++i) {
            int digit = value.charAt(i) - '0';
            if (digit < 0 || digit > 9 || result > (Long.MAX_VALUE - digit) / 10) return -1;
            result = result * 10 + digit;
        }
        return result;
    }
}
