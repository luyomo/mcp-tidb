output "vpc_id" {
  value = aws_vpc.this.id
}

output "vpc_cidr" {
  value = aws_vpc.this.cidr_block
}

output "private_subnet_ids" {
  value = [for az in local.azs : aws_subnet.private[az].id]
}

output "public_subnet_ids" {
  value = [for az in local.azs : aws_subnet.public[az].id]
}

output "private_route_table_ids" {
  description = "Add peering / transit routes here if the VPC is connected to others later"
  value       = [for az in local.azs : aws_route_table.private[az].id]
}

output "nat_public_ips" {
  description = "Egress IPs of the ECS tasks, for allowlists (e.g. a TiDB public endpoint)"
  value       = [for az in local.nat_azs : aws_eip.nat[az].public_ip]
}

output "meta_db_endpoint_dns" {
  description = "Private DNS name of the regional TiDB Cloud meta DB endpoint, if enabled"
  value       = try(aws_vpc_endpoint.meta_db[0].dns_entry[0].dns_name, null)
}

output "meta_db_endpoint_security_group_id" {
  description = "Security group attached to the regional TiDB Cloud endpoint, if enabled"
  value       = try(aws_security_group.meta_db_endpoint[0].id, null)
}
