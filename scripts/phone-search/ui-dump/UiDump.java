import android.app.UiAutomation;
import android.graphics.Rect;
import android.view.accessibility.AccessibilityNodeInfo;

/**
 * Prints the front window as `uiautomator dump` does (text, resource-id, class, package,
 * bounds of the visible nodes) but without its wait for one second free of screen events:
 * a page with a rotating banner or a countdown never has one ("could not get idle state").
 *
 * Read-only: it connects, reads, prints, disconnects. It sends no input and keeps nothing.
 * Runs in the adb shell with classes the phone already has (see build.sh):
 *   CLASSPATH=<this dex>:/system/framework/uiautomator.jar app_process /system/bin UiDump
 */
public final class UiDump {
    private static final int MAX_DEPTH = 100;

    public static void main(String[] args) {
        int rc = 1;
        try {
            Class<?> type = Class.forName("com.android.uiautomator.core.UiAutomationShellWrapper");
            Object shell = type.getConstructor().newInstance();
            type.getMethod("connect").invoke(shell);
            try {
                type.getMethod("setCompressedLayoutHierarchy", boolean.class).invoke(shell, false);
                UiAutomation ui = (UiAutomation) type.getMethod("getUiAutomation").invoke(shell);
                AccessibilityNodeInfo root = null;
                for (int i = 0; i < 20 && root == null; i++) { // the connection needs a moment
                    Thread.sleep(100);
                    root = ui.getRootInActiveWindow();
                }
                if (root == null) {
                    System.err.println("no active window");
                } else {
                    StringBuilder out = new StringBuilder(1 << 17).append("<hierarchy>");
                    write(root, out, 0);
                    System.out.println(out.append("</hierarchy>"));
                    System.out.flush();
                    rc = 0;
                }
            } finally {
                type.getMethod("disconnect").invoke(shell);
            }
        } catch (Throwable t) {
            System.err.println(t);
        }
        System.exit(rc);
    }

    private static void write(AccessibilityNodeInfo n, StringBuilder out, int depth) {
        Rect b = new Rect();
        n.getBoundsInScreen(b);
        out.append("<node");
        attr(out, "text", n.getText());
        attr(out, "resource-id", n.getViewIdResourceName());
        attr(out, "class", n.getClassName());
        attr(out, "package", n.getPackageName());
        out.append(" bounds=\"[").append(b.left).append(',').append(b.top).append("][")
            .append(b.right).append(',').append(b.bottom).append("]\">");
        for (int i = 0; depth < MAX_DEPTH && i < n.getChildCount(); i++) {
            AccessibilityNodeInfo child = n.getChild(i);
            if (child != null && child.isVisibleToUser()) write(child, out, depth + 1);
        }
        out.append("</node>");
    }

    private static void attr(StringBuilder out, String name, CharSequence value) {
        out.append(' ').append(name).append("=\"");
        for (int i = 0; value != null && i < value.length(); i++) {
            char c = value.charAt(i);
            switch (c) {
                case '<': out.append("&lt;"); break;
                case '>': out.append("&gt;"); break;
                case '&': out.append("&amp;"); break;
                case '"': out.append("&quot;"); break;
                default: out.append(c < ' ' ? ' ' : c);
            }
        }
        out.append('"');
    }
}
