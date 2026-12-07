import { CanActivate, ExecutionContext, Inject, Injectable, UnauthorizedException } from '@nestjs/common';
import { createHash, createHmac, timingSafeEqual } from 'crypto';
import { REDIS_CLIENT } from '../redis/redis.module';

const CLOCK_SKEW_MS = 5 * 60 * 1000;
const UUID_V4_OR_HEX_RE = /^[A-Za-z0-9_-]{16,128}$/;

@Injectable()
export class TranscriptionInternalGuard implements CanActivate {
    constructor(@Inject(REDIS_CLIENT) private readonly redis: any) { }

    private getSecret(): string {
        const secret = (process.env.PBX_TRANSCRIPTION_SERVICE_SECRET || '').trim();
        if (!secret || Buffer.byteLength(secret) < 32) {
            throw new UnauthorizedException('Transcription internal service authentication is not configured');
        }
        return secret;
    }

    async canActivate(context: ExecutionContext): Promise<boolean> {
        const req = context.switchToHttp().getRequest();
        const timestamp = req.headers['x-pbx-service-time'];
        const nonce = req.headers['x-pbx-service-nonce'];
        const received = req.headers['x-pbx-service-signature'];

        if (
            typeof timestamp !== 'string' ||
            !/^\d{13}$/.test(timestamp) ||
            Math.abs(Date.now() - Number(timestamp)) > CLOCK_SKEW_MS ||
            typeof nonce !== 'string' ||
            !UUID_V4_OR_HEX_RE.test(nonce) ||
            typeof received !== 'string' ||
            !/^[0-9a-f]{64}$/i.test(received)
        ) {
            throw new UnauthorizedException('Invalid transcription internal request headers');
        }

        const customerId = typeof req.headers['x-pbx-customer-id'] === 'string' ? req.headers['x-pbx-customer-id'] : '';
        const idempotencyKey = typeof req.headers['idempotency-key'] === 'string' ? req.headers['idempotency-key'] : '';
        const bodyBuf: Buffer = Buffer.isBuffer(req.rawBody)
            ? req.rawBody
            : req.method === 'GET' || req.method === 'HEAD'
                ? Buffer.alloc(0)
                : Buffer.from(JSON.stringify(req.body ?? {}));

        const bodyDigest = createHash('sha256').update(bodyBuf).digest('hex');
        const expected = createHmac('sha256', this.getSecret())
            .update(`${String(req.method).toUpperCase()}\n${req.originalUrl}\n${timestamp}\n${nonce}\n${bodyDigest}\n${customerId}\n${idempotencyKey}`)
            .digest('hex');

        if (!timingSafeEqual(Buffer.from(expected, 'hex'), Buffer.from(received.trim().toLowerCase(), 'hex'))) {
            throw new UnauthorizedException('Invalid transcription internal request signature');
        }

        if (!this.redis?.isOpen) {
            throw new UnauthorizedException('Replay protection unavailable');
        }
        const accepted = await this.redis.set(`pbx:transcription-nonce:${nonce}`, '1', { NX: true, EX: 600 });
        if (accepted !== 'OK') {
            throw new UnauthorizedException('Replayed transcription internal request');
        }
        return true;
    }
}
