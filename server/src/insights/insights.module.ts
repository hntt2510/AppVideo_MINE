import { Module } from '@nestjs/common';
import { EncryptionService } from '../common/services/encryption.service';
import { ProxyModule } from '../proxies/proxy.module';
import { InsightsController } from './insights.controller';
import { InsightsService } from './insights.service';

@Module({
  imports: [ProxyModule],
  controllers: [InsightsController],
  providers: [InsightsService, EncryptionService],
  exports: [InsightsService],
})
export class InsightsModule {}
