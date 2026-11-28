package dev.openhands.operator;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.DownloadManager;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.net.Uri;
import android.os.Bundle;
import android.text.InputType;
import android.view.Gravity;
import android.view.KeyEvent;
import android.view.View;
import android.view.ViewGroup;
import android.webkit.CookieManager;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.DownloadListener;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;

/**
 * Thin Android shell around the AI Business Operator web app.
 *
 * The server does the real work (research, planning, tool calls). This activity
 * only hosts the interface, keeps the login cookie, and remembers which server
 * address you use. It deliberately holds no credentials and no business logic.
 */
public class MainActivity extends Activity {

    private static final String PREFS = "operator";
    private static final String KEY_SERVER = "server_url";
    private static final int REQ_FILE = 1001;

    private WebView web;
    private LinearLayout errorPanel;
    private String serverUrl;
    private ValueCallback<Uri[]> fileCallback;
    /** True when the main frame failed, so onPageFinished must not hide the error. */
    private boolean loadFailed;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        serverUrl = getPreferences().getString(KEY_SERVER, null);
        if (serverUrl == null || serverUrl.isEmpty()) {
            showServerSetup();
        } else {
            showWebView(serverUrl);
        }
    }

    private SharedPreferences getPreferences() {
        return getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    /** First run: ask for the server address instead of failing silently. */
    private void showServerSetup() {
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(dp(24), dp(48), dp(24), dp(24));

        TextView title = new TextView(this);
        title.setText(getString(R.string.settings_title));
        title.setTextSize(22);
        title.setTextColor(Color.parseColor("#111827"));
        root.addView(title);

        TextView help = new TextView(this);
        help.setText(getString(R.string.settings_help));
        help.setTextSize(14);
        help.setTextColor(Color.parseColor("#4b5563"));
        help.setPadding(0, dp(12), 0, dp(16));
        root.addView(help);

        final EditText input = new EditText(this);
        input.setHint(getString(R.string.settings_hint));
        input.setInputType(InputType.TYPE_TEXT_VARIATION_URI);
        input.setSingleLine(true);
        if (serverUrl != null && !serverUrl.isEmpty()) {
            input.setText(serverUrl);
            input.setSelection(input.getText().length());
        }
        root.addView(input);

        Button save = new Button(this);
        save.setText(getString(R.string.settings_save));
        save.setOnClickListener(v -> {
            String value = normalise(input.getText().toString());
            if (value.isEmpty()) {
                input.setError("Enter a server address");
                return;
            }
            getPreferences().edit().putString(KEY_SERVER, value).apply();
            serverUrl = value;
            showWebView(value);
        });
        root.addView(save);

        setContentView(root);
    }

    /** Returns "scheme://host[:port]" so two URLs can be compared by origin. */
    private static String originOf(String url) {
        if (url == null) return null;
        Uri u = Uri.parse(url.trim());
        String scheme = u.getScheme();
        String host = u.getHost();
        if (scheme == null || host == null) return null;
        int port = u.getPort();
        return scheme.toLowerCase() + "://" + host.toLowerCase() + (port > 0 ? ":" + port : "");
    }

    /** Accepts "example.com" as well as a full URL, and strips a trailing slash. */
    private String normalise(String raw) {
        String v = raw == null ? "" : raw.trim();
        if (v.isEmpty()) return "";
        if (!v.startsWith("http://") && !v.startsWith("https://")) {
            v = "https://" + v;
        }
        while (v.endsWith("/")) v = v.substring(0, v.length() - 1);
        return v;
    }

    @SuppressLint("SetJavaScriptEnabled")
    private void showWebView(String url) {
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);

        errorPanel = buildErrorPanel(root);

        web = new WebView(this);
        root.addView(web, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f));

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setLoadWithOverviewMode(true);
        s.setUseWideViewPort(true);
        s.setMediaPlaybackRequiresUserGesture(false);

        CookieManager.getInstance().setAcceptCookie(true);
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, true);

        // Backup restore needs a file picker: the export/import screen uses a file
        // input, and without this a WebView silently does nothing when you tap it.
        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onProgressChanged(WebView view, int newProgress) {
                // Any real progress means the main frame did load, so a later
                // onPageFinished can safely clear the error panel.
                if (newProgress > 20) loadFailed = false;
            }

            @Override
            public boolean onShowFileChooser(WebView view,
                                             ValueCallback<Uri[]> callback,
                                             FileChooserParams params) {
                if (fileCallback != null) fileCallback.onReceiveValue(null);
                fileCallback = callback;
                Intent pick;
                try {
                    pick = params.createIntent();
                } catch (Exception e) {
                    pick = new Intent(Intent.ACTION_GET_CONTENT);
                    pick.setType("*/*");
                }
                try {
                    startActivityForResult(pick, REQ_FILE);
                    return true;
                } catch (Exception e) {
                    fileCallback = null;
                    return false;
                }
            }
        });

        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri u = request.getUrl();
                // Keep our own origin inside the app; send everything else to the browser.
                // Compare origins rather than raw prefixes: "https://host.evil.com"
                // starts with "https://host", so a prefix test would keep hostile
                // links inside the app, and a typed URL without a scheme would be
                // treated as foreign and kicked out to the browser.
                if (sameOrigin(u)) return false;
                startActivity(new Intent(Intent.ACTION_VIEW, u));
                return true;
            }

            private boolean sameOrigin(Uri u) {
                String origin = originOf(serverUrl);
                return origin != null && origin.equals(originOf(u.toString()));
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                // A failed load still ends with onPageFinished, so only clear the
                // error panel for a page that actually rendered something. Otherwise
                // this hides the message and the "Change server address" button,
                // leaving a blank screen with no way out.
                if (loadFailed) return;
                errorPanel.setVisibility(View.GONE);
                web.setVisibility(View.VISIBLE);
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                // Sub-resource failures (one icon, one API call) must not blank the app.
                if (request.isForMainFrame()) {
                    loadFailed = true;
                    showError();
                }
            }
        });

        // Reports are offered as downloads; hand them to Android's download manager.
        web.setDownloadListener(new DownloadListener() {
            @Override
            public void onDownloadStart(String url, String userAgent, String contentDisposition,
                                        String mimetype, long contentLength) {
                DownloadManager.Request req = new DownloadManager.Request(Uri.parse(url));
                req.addRequestHeader("Cookie", CookieManager.getInstance().getCookie(url));
                req.setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
                DownloadManager dm = (DownloadManager) getSystemService(Context.DOWNLOAD_SERVICE);
                if (dm != null) dm.enqueue(req);
            }
        });

        web.loadUrl(url);
        setContentView(root);
    }

    private LinearLayout buildErrorPanel(LinearLayout parent) {
        LinearLayout panel = new LinearLayout(this);
        panel.setOrientation(LinearLayout.VERTICAL);
        panel.setGravity(Gravity.CENTER);
        panel.setPadding(dp(24), dp(24), dp(24), dp(24));
        panel.setVisibility(View.GONE);

        TextView title = new TextView(this);
        title.setText(getString(R.string.offline_title));
        title.setTextSize(20);
        panel.addView(title);

        TextView body = new TextView(this);
        body.setText(getString(R.string.offline_body));
        body.setTextSize(14);
        body.setPadding(0, dp(12), 0, dp(16));
        panel.addView(body);

        Button retry = new Button(this);
        retry.setText(getString(R.string.retry));
        retry.setOnClickListener(v -> {
            loadFailed = false;
            errorPanel.setVisibility(View.GONE);
            web.setVisibility(View.VISIBLE);
            web.reload();
        });
        panel.addView(retry);

        Button change = new Button(this);
        change.setText(getString(R.string.change_server));
        change.setOnClickListener(v -> showServerSetup());
        panel.addView(change);

        parent.addView(panel, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f));
        return panel;
    }

    private void showError() {
        if (errorPanel != null) {
            errorPanel.setVisibility(View.VISIBLE);
            web.setVisibility(View.GONE);
        }
    }

    /** Returns the file the user picked for a backup import back to the page. */
    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        if (requestCode == REQ_FILE) {
            Uri[] result = null;
            if (resultCode == RESULT_OK && data != null) {
                if (data.getData() != null) {
                    result = new Uri[]{data.getData()};
                } else if (data.getClipData() != null) {
                    int n = data.getClipData().getItemCount();
                    result = new Uri[n];
                    for (int i = 0; i < n; i++) {
                        result[i] = data.getClipData().getItemAt(i).getUri();
                    }
                }
            }
            if (fileCallback != null) {
                fileCallback.onReceiveValue(result);
                fileCallback = null;
            }
            return;
        }
        super.onActivityResult(requestCode, resultCode, data);
    }

    /** Back navigates the app's own history before leaving the activity. */
    @Override
    public boolean onKeyDown(int keyCode, KeyEvent event) {
        if (keyCode == KeyEvent.KEYCODE_BACK && web != null && web.canGoBack()) {
            web.goBack();
            return true;
        }
        return super.onKeyDown(keyCode, event);
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }
}
