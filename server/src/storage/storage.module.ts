import { Global, Module } from '@nestjs/common';
import { StorageService } from './storage.service';
import { GoogleDriveService } from './google-drive.service';
import { EncryptionService } from '../common/services/encryption.service';
import { ProxyAgentService } from '../common/services/proxy-agent.service';

@Global()
@Module({
  providers: [EncryptionService, ProxyAgentService, GoogleDriveService, StorageService],
  exports: [ProxyAgentService, GoogleDriveService, StorageService],
})
export class StorageModule {}
