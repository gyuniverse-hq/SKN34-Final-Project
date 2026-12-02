output "cluster_name" {
  description = "EKS cluster name (for aws eks update-kubeconfig)."
  value       = module.eks.cluster_name
}

output "region" {
  description = "AWS region of every resource."
  value       = var.region
}

output "configure_kubectl" {
  description = "Run once on your machine to use kubectl/helm against the cluster."
  value       = "aws eks update-kubeconfig --name ${module.eks.cluster_name} --region ${var.region}"
}

output "postgres_endpoint" {
  description = "Production RDS endpoint (the full URL is in Secrets Manager vishue/production/api)."
  value       = aws_db_instance.main.address
}

output "redis_endpoint" {
  description = "Production ElastiCache primary endpoint (TLS)."
  value       = local.redis_host
}

output "secret_names" {
  description = "Secrets Manager entries to fill with API keys."
  value       = [for s in aws_secretsmanager_secret.app : s.name]
}

output "ops_bucket" {
  description = "Private S3 bucket for dumps, backups, and non-secret assets (prefix dumps/ expires after 90 days)."
  value       = aws_s3_bucket.ops.bucket
}

output "ops_bucket_arn" {
  description = "ARN of the ops bucket (for IAM policies / restore jobs)."
  value       = aws_s3_bucket.ops.arn
}

output "gha_ecr_push_role_arn" {
  description = "GitHub Actions OIDC role for ECR push. Store as repo secret AWS_ROLE_TO_ASSUME."
  value       = aws_iam_role.gha_ecr_push.arn
}
