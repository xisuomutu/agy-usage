import { McpBridge } from './api/client';
import { mountApp } from './appMount';

const boot = (): void => {
  mountApp(new McpBridge());
};

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', boot, { once: true });
} else {
  boot();
}
