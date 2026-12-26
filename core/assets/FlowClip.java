import java.lang.reflect.Constructor;
import java.lang.reflect.Method;
import java.nio.charset.StandardCharsets;
import java.util.Base64;

public class FlowClip {
    private static Object findEditable(Object node) throws Exception {
        if (node == null) return null;
        Class<?> cls = node.getClass();
        boolean isEditable = (Boolean) cls.getMethod("isEditable").invoke(node);
        boolean isFocused = (Boolean) cls.getMethod("isFocused").invoke(node);
        CharSequence className = (CharSequence) cls.getMethod("getClassName").invoke(node);
        if (isEditable && isFocused) return node;
        int count = (Integer) cls.getMethod("getChildCount").invoke(node);
        Object fallback = (isEditable || (className != null && className.toString().contains("EditText"))) ? node : null;
        for (int i = 0; i < count; i++) {
            Object child = cls.getMethod("getChild", int.class).invoke(node, i);
            Object found = findEditable(child);
            if (found != null) {
                boolean fFocused = (Boolean) found.getClass().getMethod("isFocused").invoke(found);
                if (fFocused) return found;
                if (fallback == null) fallback = found;
            }
        }
        return fallback;
    }

    private static boolean setTextViaUiAutomation(String text) throws Exception {
        Class<?> handlerThreadClass = Class.forName("android.os.HandlerThread");
        Object ht = handlerThreadClass.getConstructor(String.class).newInstance("FlowClipHT");
        handlerThreadClass.getMethod("start").invoke(ht);
        Object looper = handlerThreadClass.getMethod("getLooper").invoke(ht);

        Class<?> connClass = Class.forName("android.app.UiAutomationConnection");
        Object conn = connClass.getConstructor().newInstance();

        Class<?> uiAutoClass = Class.forName("android.app.UiAutomation");
        Class<?> looperClass = Class.forName("android.os.Looper");
        Class<?> iConnClass = Class.forName("android.app.IUiAutomationConnection");
        Object uiAuto = uiAutoClass.getConstructor(looperClass, iConnClass).newInstance(looper, conn);

        uiAutoClass.getMethod("connect").invoke(uiAuto);
        try {
            Thread.sleep(200);
            Object root = uiAutoClass.getMethod("getRootInActiveWindow").invoke(uiAuto);
            Object target = findEditable(root);
            if (target == null) {
                System.err.println("NO_EDITABLE_NODE");
                return false;
            }
            Class<?> bundleClass = Class.forName("android.os.Bundle");
            Object args = bundleClass.getConstructor().newInstance();
            // ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE = "ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE"
            bundleClass.getMethod("putCharSequence", String.class, CharSequence.class)
                    .invoke(args, "ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE", text);
            // ACTION_SET_TEXT = 0x00200000 = 2097152
            boolean ok = (Boolean) target.getClass()
                    .getMethod("performAction", int.class, bundleClass)
                    .invoke(target, 2097152, args);
            if (ok) return true;
            // Fallback: ACTION_PASTE = 0x00008000 = 32768
            return (Boolean) target.getClass()
                    .getMethod("performAction", int.class)
                    .invoke(target, 32768);
        } finally {
            try { uiAutoClass.getMethod("disconnect").invoke(uiAuto); } catch (Throwable ignored) {}
            try { handlerThreadClass.getMethod("quitSafely").invoke(ht); } catch (Throwable ignored) {}
        }
    }

    private static void setClipboard(String text) throws Exception {
        Class<?> smClass = Class.forName("android.os.ServiceManager");
        Object binder = smClass.getMethod("getService", String.class).invoke(null, "clipboard");
        Class<?> stubClass = Class.forName("android.content.IClipboard$Stub");
        Class<?> ibinderClass = Class.forName("android.os.IBinder");
        Object clipboard = stubClass.getMethod("asInterface", ibinderClass).invoke(null, binder);

        Class<?> clipDataClass = Class.forName("android.content.ClipData");
        Object clip = clipDataClass.getMethod("newPlainText", CharSequence.class, CharSequence.class)
                .invoke(null, "flow", text);

        for (Method m : clipboard.getClass().getMethods()) {
            if (!m.getName().equals("setPrimaryClip")) continue;
            Class<?>[] p = m.getParameterTypes();
            if (p.length == 2 && p[0] == clipDataClass && p[1] == String.class) {
                m.invoke(clipboard, clip, "com.android.shell");
                return;
            }
            if (p.length == 3 && p[0] == clipDataClass && p[1] == String.class && p[2] == int.class) {
                m.invoke(clipboard, clip, "com.android.shell", 0);
                return;
            }
            if (p.length == 4 && p[0] == clipDataClass && p[1] == String.class && p[2] == String.class && p[3] == int.class) {
                m.invoke(clipboard, clip, "com.android.shell", null, 0);
                return;
            }
            if (p.length == 5 && p[0] == clipDataClass && p[1] == String.class && p[2] == String.class && p[3] == int.class && p[4] == int.class) {
                m.invoke(clipboard, clip, "com.android.shell", null, 0, 0);
                return;
            }
        }
    }

    private static void injectFingerTap(float x, float y) throws Exception {
        Class<?> imClass = Class.forName("android.hardware.input.InputManager");
        Object im = imClass.getMethod("getInstance").invoke(null);
        Class<?> ieClass = Class.forName("android.view.InputEvent");
        Method inject = imClass.getMethod("injectInputEvent", ieClass, int.class);

        Class<?> meClass = Class.forName("android.view.MotionEvent");
        Class<?> ppClass = Class.forName("android.view.MotionEvent$PointerProperties");
        Class<?> pcClass = Class.forName("android.view.MotionEvent$PointerCoords");

        Object pp = ppClass.getConstructor().newInstance();
        ppClass.getField("id").setInt(pp, 0);
        ppClass.getField("toolType").setInt(pp, 1); // TOOL_TYPE_FINGER
        Object ppArr = java.lang.reflect.Array.newInstance(ppClass, 1);
        java.lang.reflect.Array.set(ppArr, 0, pp);

        Object pc = pcClass.getConstructor().newInstance();
        pcClass.getField("x").setFloat(pc, x);
        pcClass.getField("y").setFloat(pc, y);
        pcClass.getField("pressure").setFloat(pc, 1.0f);
        pcClass.getField("size").setFloat(pc, 1.0f);
        Object pcArr = java.lang.reflect.Array.newInstance(pcClass, 1);
        java.lang.reflect.Array.set(pcArr, 0, pc);

        Method obtain = meClass.getMethod(
                "obtain",
                long.class, long.class, int.class, int.class,
                ppArr.getClass(), pcArr.getClass(),
                int.class, int.class, float.class, float.class,
                int.class, int.class, int.class, int.class);
        long now = (Long) Class.forName("android.os.SystemClock").getMethod("uptimeMillis").invoke(null);
        // ACTION_DOWN=0, ACTION_UP=1, SOURCE_TOUCHSCREEN=4098
        Object down = obtain.invoke(null, now, now, 0, 1, ppArr, pcArr, 0, 0, 1.0f, 1.0f, 0, 0, 4098, 0);
        Object up = obtain.invoke(null, now, now + 40, 1, 1, ppArr, pcArr, 0, 0, 1.0f, 1.0f, 0, 0, 4098, 0);
        inject.invoke(im, down, 2);
        Thread.sleep(40);
        inject.invoke(im, up, 2);
    }

    public static void main(String[] args) throws Exception {
        if (args.length == 0) {
            System.err.println("Usage: FlowClip <base64-utf8-text> | FlowClip --tap <x> <y>");
            System.exit(2);
        }
        if ("--tap".equals(args[0]) && args.length >= 3) {
            injectFingerTap(Float.parseFloat(args[1]), Float.parseFloat(args[2]));
            System.out.println("OK");
            return;
        }
        String text = new String(Base64.getDecoder().decode(args[0]), StandardCharsets.UTF_8);
        try { setClipboard(text); } catch (Throwable ignored) {}
        boolean ok = setTextViaUiAutomation(text);
        System.out.println(ok ? "OK" : "FAIL");
        if (!ok) System.exit(1);
    }
}
