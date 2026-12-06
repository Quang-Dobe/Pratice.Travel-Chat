using Microsoft.EntityFrameworkCore.Migrations;

#nullable disable

namespace TravelChat.User.Data.Migrations;

public partial class AddUserProfiles : Migration
{
    protected override void Up(MigrationBuilder migrationBuilder)
    {
        migrationBuilder.CreateTable(
            name: "user_profiles",
            columns: table => new
            {
                user_id = table.Column<Guid>(type: "uuid", nullable: false),
                nationality = table.Column<string>(type: "character varying(100)", maxLength: 100, nullable: true),
                second_passport = table.Column<string>(type: "character varying(100)", maxLength: 100, nullable: true),
                home_city = table.Column<string>(type: "character varying(100)", maxLength: 100, nullable: true),
                language = table.Column<string>(type: "character varying(100)", maxLength: 100, nullable: true),
                updated_at = table.Column<DateTimeOffset>(type: "timestamp with time zone", nullable: false)
            },
            constraints: table =>
            {
                table.PrimaryKey("pk_user_profiles", x => x.user_id);
                table.ForeignKey(
                    name: "fk_user_profiles_users_user_id",
                    column: x => x.user_id,
                    principalTable: "users",
                    principalColumn: "id",
                    onDelete: ReferentialAction.Cascade);
            });
    }

    protected override void Down(MigrationBuilder migrationBuilder)
    {
        migrationBuilder.DropTable(
            name: "user_profiles");
    }
}
