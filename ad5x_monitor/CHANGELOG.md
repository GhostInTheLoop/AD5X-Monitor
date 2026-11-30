# Changelog

## 0.2.0
- The printer is now found automatically: the IP address and serial number are optional. Set "Network to scan"
  (for example 192.168.1.0/24) because broadcast discovery cannot leave the add-on container.
- If a serial number is set, only a printer reporting that serial is accepted.
- The add-on follows the printer if its IP address changes.

## 0.1.0
- First release: monitoring panel and printer controls through Home Assistant ingress.
