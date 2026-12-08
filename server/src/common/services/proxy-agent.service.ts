import { BadRequestException, Injectable, Logger } from '@nestjs/common';
import axios, { AxiosRequestConfig } from 'axios';
import { EncryptionService } from './encryption.service';

// eslint-disable-next-line @typescript-eslint/no-var-requires
const { HttpsProxyAgent } = require('https-proxy-agent') as { HttpsProxyAgent: new (url: string) => any };
// eslint-disable-next-line @typescript-eslint/no-var-requires
const { SocksProxyAgent } = require('socks-proxy-agent') as { SocksProxyAgent: new (url: string) => any };

export interface ParsedProxyInput {
  protocol: 'http' | 'https' | 'socks5';
  host: string;
  port: number;
  username?: string;
  password?: string;
}

export interface ProxyProfileLike {
  id?: string;
  label?: string;
  protocol: string;
  host: string;
  port: number;
  usernameEncrypted?: string | null;
  passwordEncrypted?: string | null;
  isActive?: boolean;
  lastResolvedIp?: string | null;
}

export interface AccountWithProxyLike {
  id?: string;
  accountName?: string;
  proxyId?: string | null;
  proxyMode?: string | null;
  proxy?: ProxyProfileLike | null;
}

export interface ProxyTestResult {
  ok: boolean;
  resolvedIp?: string;
  country?: string;
  city?: string;
  ispName?: string;
  latencyMs?: number;
  error?: string;
}

function isValidPort(raw: string): boolean {
  if (!/^\d{1,5}$/.test(String(raw || '').trim())) return false;
  const n = Number(raw);
  return Number.isInteger(n) && n >= 1 && n <= 65535;
}

function isIpv4OrFqdn(raw: string): boolean {
  const s = String(raw || '').trim();
  if (!s || /\s/.test(s)) return false;
  if (/^(?:\d{1,3}\.){3}\d{1,3}$/.test(s)) {
    return s.split('.').every((oct) => Number(oct) >= 0 && Number(oct) <= 255);
  }
  return /^[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+$/.test(s);
}

function normalizeProtocol(raw: string): 'http' | 'https' | 'socks5' {
  const p = String(raw || 'http').trim().toLowerCase();
  if (p === 'https') return 'https';
  if (p.startsWith('socks')) return 'socks5';
  return 'http';
}

function safeDecodeCred(val: string): string {
  try {
    return decodeURIComponent(val);
  } catch {
    return val;
  }
}

@Injectable()
export class ProxyAgentService {
  private readonly logger = new Logger(ProxyAgentService.name);

  constructor(private readonly encryptionService: EncryptionService) {}

  parseProxyInput(rawInput: string, defaultProtocol: string = 'http'): ParsedProxyInput {
    const clean = String(rawInput || '').trim();
    if (!clean) {
      throw new BadRequestException('Proxy string is empty.');
    }

    const defProto = normalizeProtocol(defaultProtocol);

    // Format 1: scheme://[user:pass@]host:port
    const schemeMatch = clean.match(/^(https?|socks5h?|socks4a?):\/\/(.+)$/i);
    if (schemeMatch) {
      const protocol = normalizeProtocol(schemeMatch[1]);
      const body = schemeMatch[2].replace(/\/+$/, '');
      const atIdx = body.lastIndexOf('@');
      let credsPart = '';
      let hostPortPart = body;
      if (atIdx >= 0) {
        credsPart = body.slice(0, atIdx);
        hostPortPart = body.slice(atIdx + 1);
      }
      const colonIdx = hostPortPart.lastIndexOf(':');
      if (colonIdx <= 0) {
        throw new BadRequestException(`Invalid proxy host:port in '${clean}'.`);
      }
      const host = hostPortPart.slice(0, colonIdx).trim();
      const portStr = hostPortPart.slice(colonIdx + 1).trim();
      if (!host || !isValidPort(portStr)) {
        throw new BadRequestException(`Invalid proxy host or port in '${clean}'.`);
      }
      let username: string | undefined;
      let password: string | undefined;
      if (credsPart) {
        const cIdx = credsPart.indexOf(':');
        if (cIdx >= 0) {
          username = safeDecodeCred(credsPart.slice(0, cIdx));
          password = safeDecodeCred(credsPart.slice(cIdx + 1));
        } else {
          username = safeDecodeCred(credsPart);
        }
      }
      return { protocol, host, port: Number(portStr), username, password };
    }

    // Format 2: user:pass@host:port
    if (clean.includes('@')) {
      const atIdx = clean.lastIndexOf('@');
      const credsPart = clean.slice(0, atIdx);
      const hostPortPart = clean.slice(atIdx + 1).replace(/\/+$/, '');
      const colonIdx = hostPortPart.lastIndexOf(':');
      if (colonIdx <= 0) {
        throw new BadRequestException(`Invalid proxy host:port in '${clean}'.`);
      }
      const host = hostPortPart.slice(0, colonIdx).trim();
      const portStr = hostPortPart.slice(colonIdx + 1).trim();
      if (!host || !isValidPort(portStr)) {
        throw new BadRequestException(`Invalid proxy host or port in '${clean}'.`);
      }
      const cIdx = credsPart.indexOf(':');
      return {
        protocol: defProto,
        host,
        port: Number(portStr),
        username: cIdx >= 0 ? safeDecodeCred(credsPart.slice(0, cIdx)) : safeDecodeCred(credsPart),
        password: cIdx >= 0 ? safeDecodeCred(credsPart.slice(cIdx + 1)) : '',
      };
    }

    // Format 3/4/5: host:port | host:port:user:pass | user:pass:host:port
    const parts = clean.split(':');
    if (parts.length === 2) {
      const [host, portStr] = parts;
      if (!isIpv4OrFqdn(host) || !isValidPort(portStr)) {
        throw new BadRequestException(`Invalid proxy format '${clean}'.`);
      }
      return { protocol: defProto, host: host.trim(), port: Number(portStr) };
    }

    if (parts.length === 4) {
      const [p0, p1, p2, p3] = parts;
      const firstIsHostPort = isIpv4OrFqdn(p0) && isValidPort(p1);
      const secondIsHostPort = isIpv4OrFqdn(p2) && isValidPort(p3);

      // e.g. usr_0082:PUpiafppZ!:23.172.120.194:10000 -> user:pass:host:port
      if (secondIsHostPort && !firstIsHostPort) {
        return {
          protocol: defProto,
          host: p2.trim(),
          port: Number(p3),
          username: p0,
          password: p1,
        };
      }

      // e.g. 23.172.120.194:10000:usr_0082:PUpiafppZ! -> host:port:user:pass
      if (firstIsHostPort) {
        return {
          protocol: defProto,
          host: p0.trim(),
          port: Number(p1),
          username: p2,
          password: p3,
        };
      }

      if (isValidPort(p3)) {
        return {
          protocol: defProto,
          host: p2.trim(),
          port: Number(p3),
          username: p0,
          password: p1,
        };
      }
      if (isValidPort(p1)) {
        return {
          protocol: defProto,
          host: p0.trim(),
          port: Number(p1),
          username: p2,
          password: p3,
        };
      }
    }

    throw new BadRequestException(
      `Không đọc được định dạng proxy '${clean}'. Hỗ trợ: user:pass:ip:port, ip:port:user:pass, hoặc http(s)/socks5://user:pass@ip:port.`,
    );
  }

  private decryptOptional(val?: string | null): string {
    if (!val) return '';
    try {
      return this.encryptionService.decrypt(val);
    } catch {
      return '';
    }
  }

  buildProxyUrl(proxy: ProxyProfileLike): string {
    const proto = normalizeProtocol(proxy.protocol);
    const user = this.decryptOptional(proxy.usernameEncrypted);
    const pass = this.decryptOptional(proxy.passwordEncrypted);
    const auth = user
      ? `${encodeURIComponent(user)}:${encodeURIComponent(pass)}@`
      : '';
    return `${proto}://${auth}${proxy.host}:${proxy.port}`;
  }

  maskProxyUrl(proxy: ProxyProfileLike): string {
    const proto = normalizeProtocol(proxy.protocol);
    const hasCreds = Boolean(proxy.usernameEncrypted || proxy.passwordEncrypted);
    return `${proto}://${hasCreds ? '***:***@' : ''}${proxy.host}:${proxy.port}`;
  }

  createAgentForProxy(proxy: ProxyProfileLike): any {
    const proxyUrl = this.buildProxyUrl(proxy);
    const proto = normalizeProtocol(proxy.protocol);
    if (proto === 'socks5') {
      return new SocksProxyAgent(proxyUrl);
    }
    return new HttpsProxyAgent(proxyUrl);
  }

  /**
   * Fail-Closed guard: if account requires PROXY_ALL, missing/inactive proxy aborts publishing
   * rather than leaking the Railway datacenter IP.
   */
  createAgentForAccount(
    account?: AccountWithProxyLike | null,
  ): any | undefined {
    if (!account) return undefined;
    const mode = String(account.proxyMode || 'DIRECT').trim().toUpperCase();
    if (mode !== 'PROXY_ALL') {
      return undefined;
    }

    if (!account.proxyId || !account.proxy) {
      throw new BadRequestException(
        `Tài khoản '${account.accountName || account.id}' bật chế độ Proxy nhưng chưa được gán Proxy hợp lệ — đã chặn đăng để chống lộ IP Railway.`,
      );
    }

    if (account.proxy.isActive === false) {
      throw new BadRequestException(
        `Proxy '${account.proxy.label || account.proxy.host}' của tài khoản '${account.accountName || account.id}' đang tắt hoặc lỗi — đã chặn đăng để chống lộ IP Railway.`,
      );
    }

    return this.createAgentForProxy(account.proxy);
  }

  createAxiosConfigForAccount(account?: AccountWithProxyLike | null): AxiosRequestConfig {
    const agent = this.createAgentForAccount(account);
    if (!agent) {
      return {};
    }
    return {
      httpsAgent: agent,
      httpAgent: agent,
      proxy: false,
    };
  }

  async testProxy(proxy: ProxyProfileLike): Promise<ProxyTestResult> {
    const started = Date.now();
    let agent: any;
    try {
      agent = this.createAgentForProxy(proxy);
    } catch (err: any) {
      return { ok: false, error: err?.message || 'Invalid proxy credentials' };
    }

    try {
      const geoRes = await axios.get('https://ipwho.is/', {
        httpsAgent: agent,
        httpAgent: agent,
        proxy: false,
        timeout: 10000,
      });
      const latencyMs = Date.now() - started;
      const d = geoRes.data;
      if (d && d.ip && d.success !== false) {
        return {
          ok: true,
          resolvedIp: String(d.ip),
          country: String(d.country_code || d.country || ''),
          city: String(d.city || ''),
          ispName: String(d.connection?.isp || d.connection?.org || ''),
          latencyMs,
        };
      }
    } catch {
      // Fall through to api.ipify.org
    }

    try {
      const started2 = Date.now();
      const ipRes = await axios.get('https://api.ipify.org?format=json', {
        httpsAgent: agent,
        httpAgent: agent,
        proxy: false,
        timeout: 10000,
      });
      const latencyMs = Date.now() - started2;
      const ip = String(ipRes.data?.ip || '').trim();
      if (!ip) {
        return { ok: false, error: 'Proxy did not return an outbound IP address.' };
      }
      return { ok: true, resolvedIp: ip, latencyMs };
    } catch (err: any) {
      const latencyMs = Date.now() - started;
      const msg = err?.response?.status
        ? `Proxy HTTP ${err.response.status}: ${err.message}`
        : err?.message || 'Proxy connection failed';
      this.logger.warn(`Proxy health test failed (${proxy.host}:${proxy.port}): ${msg}`);
      return { ok: false, latencyMs, error: msg };
    }
  }
}
