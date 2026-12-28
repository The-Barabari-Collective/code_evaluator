import os from 'os';
import { Worker } from 'bullmq';
import { redisConfig } from '../config/redis.js';
import queueManager from '../config/queueManager.js';
import logger from '../config/logger.js';
import { withTimeout } from '../utils/timeout.js';
import { evaluatePowerBiSubmission } from '../evaluators/powerbi/evaluatorService.js';

let powerbiWorker = null;

/**
 * Create and return the Power BI BullMQ worker with memory-safe concurrency and timeouts.
 */
export async function initializePowerbiWorker() {
  try {
    logger.info('Initializing Power BI Worker...');
    const config = queueManager.getConfig('powerbi') || {
      concurrency: 2,
      timeout: 180000,
      attempts: 2,
    };

    const cpuCount = os.cpus()?.length || 2;
    const maxSafeConcurrency = Math.min(Math.max(1, cpuCount), 3);
    const envConcurrency = parseInt(process.env.POWERBI_CONCURRENCY, 10);
    const targetConcurrency = !isNaN(envConcurrency) ? envConcurrency : (config.concurrency || 2);
    const effectiveConcurrency = Math.min(Math.max(1, targetConcurrency), maxSafeConcurrency);

    logger.info(`Power BI Worker concurrency set to ${effectiveConcurrency} (max safe cap: 3)`);

    powerbiWorker = new Worker(
      'powerbi-evaluation',
      async (job) => {
        try {
          logger.info(`Starting Power BI evaluation for Job ${job.id}`);
          const results = await withTimeout(
            evaluatePowerBiSubmission(job.data, job.id),
            config.timeout,
            `powerbi-eval-job ${job.id}`
          );
          logger.info(`Power BI Job ${job.id} completed with status: ${results.evaluation_status}`);
          return results;
        } catch (err) {
          logger.error(`Power BI Job ${job.id} failed: ${err.message}`);
          throw err;
        }
      },
      {
        connection: redisConfig,
        prefix: process.env.QUEUE_PREFIX || 'local',
        concurrency: effectiveConcurrency,
        limiter: config.limiter || { max: 20, duration: 5000 },
        drainDelay: 5,
        maxStalledCount: 3,
        stalledInterval: 30000,
        lockDuration: 300000,
      }
    );

    powerbiWorker.on('completed', (job) => {
      logger.info(`Power BI Job ${job.id} finished successfully`);
    });
    powerbiWorker.on('failed', (job, err) => {
      logger.error(`Power BI Job ${job?.id} failed with error:`, err);
    });
    powerbiWorker.on('error', (err) => {
      logger.error('Power BI Worker connection error:', err);
    });

    logger.info('Power BI Worker initialized successfully');
    return powerbiWorker;
  } catch (err) {
    logger.error('Failed to initialize Power BI Worker:', err);
    throw err;
  }
}

export async function stopPowerbiWorker() {
  if (powerbiWorker) {
    logger.info('Stopping Power BI Worker...');
    await powerbiWorker.close();
    powerbiWorker = null;
    logger.info('Power BI Worker stopped');
  }
}

export function getPowerbiWorker() {
  return powerbiWorker;
}
