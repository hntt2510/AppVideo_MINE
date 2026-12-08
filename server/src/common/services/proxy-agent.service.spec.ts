import { Test, TestingModule } from '@nestjs/testing';
import { ConfigService } from '@nestjs/config';
import { BadRequestException } from '@nestjs/common';
import axios from 'axios';
import { EncryptionService } from './encryption.service';
import { ProxyAgentService } from './proxy-agent.service';

jest.mock('axios');
const mockedAxios = axios as jest.Mocked<typeof axios>;

describe('ProxyAgentService', () => {
  let service: ProxyAgentService;
  let encryptionService: EncryptionService;

  beforeEach(async () => {
    const module: TestingModule = await Test.createTestingModule({
      providers: [
        ProxyAgentService,
        EncryptionService,
        {
          provide: ConfigService,
          useValue: {
            get: (key: string, def?: any) => (key === 'ENCRYPTION_KEY' ? 'test_proxy_encryption_secret_32ch' : def),
          },
        },
      ],
    }).compile();

    service = module.get<ProxyAgentService>(ProxyAgentService);
    encryptionService = module.get<EncryptionService>(EncryptionService);
    mockedAxios.get.mockReset();
  });

  it('parses user:pass:host:port including special password characters cleanly', () => {
    const parsed = service.parseProxyInput('usr_0082:PUpiafppZ!:23.172.120.194:10000');
    expect(parsed).toEqual({
      protocol: 'http',
      host: '23.172.120.194',
      port: 10000,
      username: 'usr_0082',
      password: 'PUpiafppZ!',
    });
  });

  it('parses host:port:user:pass, scheme URLs, user:pass@host:port, and host:port', () => {
    expect(service.parseProxyInput('103.10.20.30:8080:u1:p1')).toEqual({
      protocol: 'http',
      host: '103.10.20.30',
      port: 8080,
      username: 'u1',
      password: 'p1',
    });
    expect(service.parseProxyInput('socks5://u2:p%212@14.1.2.3:1080')).toEqual({
      protocol: 'socks5',
      host: '14.1.2.3',
      port: 1080,
      username: 'u2',
      password: 'p!2',
    });
    expect(service.parseProxyInput('u3:p3@14.1.2.4:8888')).toEqual({
      protocol: 'http',
      host: '14.1.2.4',
      port: 8888,
      username: 'u3',
      password: 'p3',
    });
    expect(service.parseProxyInput('14.1.2.5:3128')).toEqual({
      protocol: 'http',
      host: '14.1.2.5',
      port: 3128,
    });
  });

  it('URL-encodes credentials in buildProxyUrl and hides secrets in maskProxyUrl', () => {
    const proxy = {
      protocol: 'http',
      host: '23.172.120.194',
      port: 10000,
      usernameEncrypted: encryptionService.encrypt('usr_0082'),
      passwordEncrypted: encryptionService.encrypt('PUpiafppZ!'),
      isActive: true,
    };

    expect(service.buildProxyUrl(proxy)).toBe('http://usr_0082:PUpiafppZ!@23.172.120.194:10000');
    const masked = service.maskProxyUrl(proxy);
    expect(masked).toBe('http://***:***@23.172.120.194:10000');
    expect(masked).not.toContain('PUpiafppZ');
  });

  it('returns empty Axios config for DIRECT and rejects missing/inactive proxy (Fail-Closed)', () => {
    expect(service.createAxiosConfigForAccount({ proxyMode: 'DIRECT' })).toEqual({});

    expect(() =>
      service.createAxiosConfigForAccount({ id: 'a1', accountName: 'acc1', proxyMode: 'PROXY_ALL', proxyId: null, proxy: null }),
    ).toThrow(BadRequestException);

    expect(() =>
      service.createAxiosConfigForAccount({
        id: 'a1',
        accountName: 'acc1',
        proxyMode: 'PROXY_ALL',
        proxyId: 'p1',
        proxy: { id: 'p1', label: 'VN-1', protocol: 'http', host: '1.2.3.4', port: 8000, isActive: false },
      }),
    ).toThrow(BadRequestException);

    const cfg = service.createAxiosConfigForAccount({
      id: 'a1',
      accountName: 'acc1',
      proxyMode: 'PROXY_ALL',
      proxyId: 'p1',
      proxy: { id: 'p1', label: 'VN-1', protocol: 'socks5', host: '1.2.3.4', port: 1080, isActive: true },
    });
    expect(cfg.proxy).toBe(false);
    expect(cfg.httpsAgent).toBeDefined();
  });

  it('returns GeoIP country, ISP, and resolved IP on testProxy()', async () => {
    mockedAxios.get.mockResolvedValueOnce({
      data: {
        ip: '23.172.120.194',
        country_code: 'US',
        city: 'Washington',
        connection: { isp: 'HYEHOST LLC' },
        success: true,
      },
    });

    const res = await service.testProxy({
      protocol: 'http',
      host: '23.172.120.194',
      port: 10000,
    });
    expect(res.ok).toBe(true);
    expect(res.resolvedIp).toBe('23.172.120.194');
    expect(res.country).toBe('US');
    expect(res.ispName).toBe('HYEHOST LLC');
  });
});
