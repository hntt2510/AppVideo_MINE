import { Body, Controller, Get, Headers, Post, Query } from '@nestjs/common';
import { ApiOperation, ApiTags } from '@nestjs/swagger';
import { DEFAULT_USER_ID } from '../common/constants';
import { InsightsService } from './insights.service';

@ApiTags('Insights')
@Controller('insights')
export class InsightsController {
  constructor(private readonly insightsService: InsightsService) {}

  @Get('overview')
  @ApiOperation({ summary: 'Get cross-platform Insights overview, daily trend, top posts and best hours' })
  async getOverview(
    @Headers('x-user-id') userIdHeader?: string,
    @Query('days') days?: string,
    @Query('platform') platform?: string,
    @Query('accountId') accountId?: string,
    @Query('postSort') postSort?: string,
    @Query('search') search?: string,
  ) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.insightsService.getOverview(userId, {
      days: days ? Number(days) : 28,
      platform,
      accountId,
      postSort,
      search,
    });
  }

  @Post('sync')
  @ApiOperation({ summary: 'Sync live insights from Facebook, Threads and YouTube APIs' })
  async syncInsights(
    @Headers('x-user-id') userIdHeader?: string,
    @Body() body?: { accountId?: string; platform?: string; days?: number; skipOverview?: boolean },
  ) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.insightsService.syncInsights(userId, body || {});
  }

  @Get('export-snapshot')
  @ApiOperation({ summary: 'Export structured Insights snapshot JSON for Google Drive 08_Analytics / Muse' })
  async exportSnapshot(
    @Headers('x-user-id') userIdHeader?: string,
    @Query('days') days?: string,
  ) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.insightsService.exportSnapshot(userId, days ? Number(days) : 28);
  }
}
