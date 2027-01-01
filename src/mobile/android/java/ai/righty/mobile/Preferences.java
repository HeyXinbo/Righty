package ai.righty.mobile;

import android.content.Context;

final class Preferences {
    static String text(Context context, String chinese, String english) {
        String language = context.getSharedPreferences("server", Context.MODE_PRIVATE).getString("language", "zh");
        return "en".equals(language) ? english : chinese;
    }
}
