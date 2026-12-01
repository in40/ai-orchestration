package com.example.hello;

import android.app.Activity;
import android.os.Bundle;
import android.widget.TextView;

/** Minimal hello-world activity: no business logic, fixture only. */
public class MainActivity extends Activity {
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        TextView view = new TextView(this);
        view.setText("Hello, world!");
        setContentView(view);
    }
}
