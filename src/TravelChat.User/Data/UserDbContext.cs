using Microsoft.EntityFrameworkCore;
using Microsoft.EntityFrameworkCore.Metadata.Builders;

namespace TravelChat.User.Data;

public sealed class AppUser
{
    public Guid Id { get; set; }

    public required string Oid { get; set; }

    public required string Name { get; set; }

    public required string Email { get; set; }

    public bool IsActive { get; set; }
}

public sealed class AppUserConfiguration : IEntityTypeConfiguration<AppUser>
{
    public void Configure(EntityTypeBuilder<AppUser> builder)
    {
        builder.ToTable("users");
        builder.HasKey(u => u.Id).HasName("pk_users");
        builder.Property(u => u.Id).HasColumnName("id").ValueGeneratedNever();
        builder.Property(u => u.Oid).HasColumnName("oid").IsRequired();
        builder.Property(u => u.Name).HasColumnName("name").IsRequired();
        builder.Property(u => u.Email).HasColumnName("email").IsRequired();
        builder.Property(u => u.IsActive).HasColumnName("is_active");
        builder.HasIndex(u => u.Oid).IsUnique().HasDatabaseName("ix_users_oid");
    }
}

public sealed class UserProfile
{
    public const int MaxLength = 100;

    public Guid UserId { get; set; }

    public string? Nationality { get; set; }

    public string? SecondPassport { get; set; }

    public string? HomeCity { get; set; }

    public string? Language { get; set; }

    public DateTimeOffset UpdatedAt { get; set; }
}

public sealed class UserProfileConfiguration : IEntityTypeConfiguration<UserProfile>
{
    public void Configure(EntityTypeBuilder<UserProfile> builder)
    {
        builder.ToTable("user_profiles");
        builder.HasKey(p => p.UserId).HasName("pk_user_profiles");
        builder.Property(p => p.UserId).HasColumnName("user_id").ValueGeneratedNever();
        builder.Property(p => p.Nationality).HasColumnName("nationality").HasMaxLength(UserProfile.MaxLength);
        builder.Property(p => p.SecondPassport).HasColumnName("second_passport").HasMaxLength(UserProfile.MaxLength);
        builder.Property(p => p.HomeCity).HasColumnName("home_city").HasMaxLength(UserProfile.MaxLength);
        builder.Property(p => p.Language).HasColumnName("language").HasMaxLength(UserProfile.MaxLength);
        builder.Property(p => p.UpdatedAt).HasColumnName("updated_at");
        builder.HasOne<AppUser>()
            .WithOne()
            .HasForeignKey<UserProfile>(p => p.UserId)
            .HasConstraintName("fk_user_profiles_users_user_id")
            .OnDelete(DeleteBehavior.Cascade);
    }
}

public sealed class UserDbContext(DbContextOptions<UserDbContext> options) : DbContext(options)
{
    public DbSet<AppUser> Users => Set<AppUser>();

    public DbSet<UserProfile> Profiles => Set<UserProfile>();

    protected override void OnModelCreating(ModelBuilder modelBuilder) =>
        modelBuilder.ApplyConfigurationsFromAssembly(typeof(UserDbContext).Assembly);
}
