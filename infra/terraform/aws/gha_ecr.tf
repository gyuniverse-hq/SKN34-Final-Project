# GitHub Actions → Amazon ECR push (OIDC). Put the role ARN in repo secret AWS_ROLE_TO_ASSUME.
# If the provider/role already exist (one-shot create), import before apply:
#   terraform import aws_iam_openid_connect_provider.github arn:aws:iam::<account>:oidc-provider/token.actions.githubusercontent.com
#   terraform import aws_iam_role.gha_ecr_push vishue-gha-ecr-push
#   terraform import aws_iam_role_policy.gha_ecr_push vishue-gha-ecr-push:EcrPush

resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
  # GitHub Actions CA thumbprints (current + previous).
  thumbprint_list = [
    "6938fd4d98bab03faadb97b34396831e3780aea1",
    "1c58a3a8518e8759bf075b76b750d4c2fae2c2bc",
  ]

  tags = {
    Project = var.name
  }
}

locals {
  gha_ecr_repos = [
    "arn:aws:ecr:${var.region}:${data.aws_caller_identity.current.account_id}:repository/vishue-api",
    "arn:aws:ecr:${var.region}:${data.aws_caller_identity.current.account_id}:repository/vishue-chatbot",
    "arn:aws:ecr:${var.region}:${data.aws_caller_identity.current.account_id}:repository/vishue-admin",
  ]
}

resource "aws_iam_role" "gha_ecr_push" {
  name = "${var.name}-gha-ecr-push"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Principal = {
        Federated = aws_iam_openid_connect_provider.github.arn
      }
      Action = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
        }
        # Unique OIDC claims include org/repo numeric IDs; still limit to approved refs only.
        StringLike = {
          "token.actions.githubusercontent.com:sub" = [
            "repo:${var.github_repository}:ref:refs/heads/main",
            "repo:${var.github_repository}:ref:refs/heads/develop",
            "repo:${var.github_repository}:environment:production",
          ]
        }
      }
    }]
  })

  tags = {
    Project = var.name
  }
}

resource "aws_iam_role_policy" "gha_ecr_push" {
  name = "EcrPush"
  role = aws_iam_role.gha_ecr_push.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "EcrAuth"
        Effect   = "Allow"
        Action   = ["ecr:GetAuthorizationToken"]
        Resource = "*"
      },
      {
        Sid    = "EcrPush"
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability",
          "ecr:BatchGetImage",
          "ecr:CompleteLayerUpload",
          "ecr:DescribeImages",
          "ecr:DescribeRepositories",
          "ecr:GetDownloadUrlForLayer",
          "ecr:InitiateLayerUpload",
          "ecr:ListImages",
          "ecr:PutImage",
          "ecr:UploadLayerPart",
        ]
        Resource = local.gha_ecr_repos
      },
    ]
  })
}
