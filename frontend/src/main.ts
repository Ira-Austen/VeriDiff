import { createApp } from "vue";
import App from "./App.vue";
import "./styles/apple.css";
import { initTheme } from "./utils/theme";

initTheme();
createApp(App).mount("#app");
