import {
  Body,
  Controller,
  Delete,
  Get,
  Headers,
  Param,
  Patch,
  Post,
} from '@nestjs/common';
import { ApiOperation, ApiTags } from '@nestjs/swagger';
import { DEFAULT_USER_ID } from '../common/constants';
import { CreateProxyDto, ProxyService, UpdateProxyDto } from './proxy.service';

@ApiTags('Proxies')
@Controller('proxies')
export class ProxyController {
  constructor(private readonly proxyService: ProxyService) {}

  @Get()
  @ApiOperation({ summary: 'List all proxy profiles with masked credentials and platform slot usage' })
  async list(@Headers('x-user-id') userIdHeader?: string) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.proxyService.listProxies(userId);
  }

  @Post()
  @ApiOperation({ summary: 'Add a proxy profile (accepts raw string or host/port fields)' })
  async create(
    @Body() body: CreateProxyDto,
    @Headers('x-user-id') userIdHeader?: string,
  ) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.proxyService.createProxy(userId, body);
  }

  @Post('bulk-import')
  @ApiOperation({ summary: 'Bulk-import multiple proxies (supports user:pass:ip:port, ip:port:user:pass, URLs)' })
  async bulkImport(
    @Body()
    body: {
      lines: string[];
      defaultProtocol?: string;
      ispType?: string;
      maxAccountsPerPlatform?: number;
      labelPrefix?: string;
    },
    @Headers('x-user-id') userIdHeader?: string,
  ) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.proxyService.bulkImportProxies(userId, body);
  }

  @Post('auto-assign')
  @ApiOperation({ summary: 'Auto-assign unassigned social accounts evenly across active proxies (respecting per-platform cap)' })
  async autoAssign(
    @Body()
    body: {
      platforms?: string[];
      accountIds?: string[];
      overwriteExisting?: boolean;
    },
    @Headers('x-user-id') userIdHeader?: string,
  ) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.proxyService.autoAssignAccounts(userId, body);
  }

  @Get(':id')
  @ApiOperation({ summary: 'Get details of a single proxy profile' })
  async getById(
    @Param('id') id: string,
    @Headers('x-user-id') userIdHeader?: string,
  ) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.proxyService.getProxyById(userId, id);
  }

  @Patch(':id')
  @ApiOperation({ summary: 'Update proxy profile metadata, credentials, capacity cap, or active toggle' })
  async update(
    @Param('id') id: string,
    @Body() body: UpdateProxyDto,
    @Headers('x-user-id') userIdHeader?: string,
  ) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.proxyService.updateProxy(userId, id, body);
  }

  @Delete(':id')
  @ApiOperation({ summary: 'Delete a proxy profile and revert linked accounts to DIRECT' })
  async delete(
    @Param('id') id: string,
    @Headers('x-user-id') userIdHeader?: string,
  ) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.proxyService.deleteProxy(userId, id);
  }

  @Post(':id/test')
  @ApiOperation({ summary: 'Test outbound IP, GeoIP country/ISP, and latency through the proxy' })
  async test(
    @Param('id') id: string,
    @Headers('x-user-id') userIdHeader?: string,
  ) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.proxyService.testAndUpdateProxy(userId, id);
  }
}
